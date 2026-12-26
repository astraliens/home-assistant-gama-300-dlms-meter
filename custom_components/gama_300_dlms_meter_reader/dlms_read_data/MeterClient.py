import os
import sys
import traceback
import json
import threading
from os import path

import logging
_LOGGER = logging.getLogger(__name__)

sys.path.append(path.dirname(__file__))  # lets the bundled Gurux packages and their imports resolve
sys.path.append(path.dirname(path.dirname(__file__)))  # parent dir, for the device_info helper

from gurux_net import GXNet
from gurux_dlms.enums import ObjectType
from gurux_dlms.objects.GXDLMSObjectCollection import GXDLMSObjectCollection
from GXDLMSReader import GXDLMSReader
from gurux_dlms.GXDLMSClient import GXDLMSClient
from gurux_common.GXCommon import GXCommon
from gurux_dlms.enums.DataType import DataType
import locale
from gurux_dlms.GXDateTime import GXDateTime
from gurux_dlms.internal._GXCommon import _GXCommon
from gurux_dlms import GXDLMSException, GXDLMSExceptionResponse, GXDLMSConfirmedServiceError, GXDLMSTranslator
from gurux_dlms import GXByteBuffer, GXDLMSTranslatorMessage, GXReplyData
from gurux_dlms.enums import RequestTypes, Security, InterfaceType
from gurux_dlms.secure.GXDLMSSecureClient import GXDLMSSecureClient
from device_info import normalize_ldn_flag_id


from gurux_common.enums import TraceLevel
from gurux_net.enums import NetworkType

from ..connection import ConnectionSettings
from ..const import TRANSPORT_SERIAL, TRANSPORT_TCP
from .SerialxMedia import SerialxMedia


# Longest HDLC information field offered to the meter.
_MAX_INFO = 128


def _create_media(connection: ConnectionSettings):
    if connection.transport == TRANSPORT_TCP:
        media = GXNet(NetworkType.TCP, connection.host, 0)
        media.port = int(connection.port)
        return media
    if connection.transport == TRANSPORT_SERIAL:
        return SerialxMedia(connection)
    raise ValueError(f"Unsupported transport: {connection.transport!r}")


class GXSettings:
    def __init__(self, connection: ConnectionSettings, meter_serial):
        self.media = None
        self.trace = TraceLevel.INFO
        self.invocationCounter = None
        self.client = GXDLMSSecureClient(True)
        # Objects to read.
        self.readObjects = []
        self.outputFile = None

        self.media = _create_media(connection)
        self.client.useLogicalNameReferencing = False
        self.client.serverAddress = GXDLMSClient.getServerAddressFromSerialNumber(int(meter_serial))
        self.client.gbtWindowSize = int(1)
        self.client.hdlcSettings.maxInfoRX = self.client.hdlcSettings.maxInfoTX = _MAX_INFO
        self.trace = 0

class MeterClientClosedError(RuntimeError):
    """Raised when connecting a client that was already closed."""


class MeterClient:
    """Blocking DLMS client. Call from an executor thread, not the event loop.

    Uses an RLock because reconnect() and read_item() call connect() while holding it.
    """

    # Logical device name, read once per session.
    _LDN_OBIS = "0.0.42.0.0.255"
    _LDN_OBIS_ATTR = 2

    def __init__(self, connection: ConnectionSettings, meter_serial):
        self.settings=GXSettings(connection, meter_serial)
        self.reader=GXDLMSReader(self.settings.client, self.settings.media, self.settings.trace, self.settings.invocationCounter)
        self.connected=False
        self.connecting=False
        self.connection=connection
        self.serial=meter_serial
        self._lock=threading.RLock()
        self._closed=False
        self._data_list_cache=None
        self._config_list_cache=None
        self._flag_id_cache=None

    def connect(self):
        """Open the transport and DLMS association. Closes the socket on failure."""
        with self._lock:
            if self._closed:
                raise MeterClientClosedError(
                    f"MeterClient for {self.connection.endpoint_label} was closed and cannot reconnect"
                )
            self.connecting=True
            # Do not keep a manufacturer from a previous session.
            self._flag_id_cache=None
            try:
                self.settings.media.open()
                self._reset_hdlc_state()
                self.reader.initializeConnection()
                self.reader.getAssociationView()
                self._read_logical_device_name()
                self.connected=True
            except Exception:
                self.connected=False
                self._close_transport()
                raise
            finally:
                self.connecting=False

    def _reset_hdlc_state(self):
        """Forget the frame counters and limits of the previous association.

        Without a DISC, after a failed connect, the meter would ignore the next AARQ.
        """
        self.settings.client.settings.resetFrameSequence()
        hdlc = self.settings.client.hdlcSettings
        hdlc.maxInfoTX = hdlc.maxInfoRX = _MAX_INFO
        hdlc.windowSizeTX = hdlc.DEFAULT_WINDOWS_SIZE_TX
        hdlc.windowSizeRX = hdlc.DEFAULT_WINDOWS_SIZE_RX

    def _read_logical_device_name(self):
        """Read the logical device name, which holds the manufacturer FLAG ID.

        read_item() cannot be used here: connected is not set yet, so it would call
        connect() again. A missing or denied object is ignored; other errors propagate.
        """
        obj = self.settings.client.objects.findByLN(ObjectType.NONE, self._LDN_OBIS)
        if obj is None:
            return
        try:
            raw = self.reader.read(obj, self._LDN_OBIS_ATTR)
        except (GXDLMSException, GXDLMSExceptionResponse, GXDLMSConfirmedServiceError):
            _LOGGER.debug("Logical device name read was denied or unsupported", exc_info=True)
            return
        self._flag_id_cache = normalize_ldn_flag_id(raw)

    def get_manufacturer_flag_id(self):
        """Cached FLAG ID of the manufacturer, or None."""
        return self._flag_id_cache

    def _close_transport(self):
        """Close media if open; never raises."""
        try:
            media=self.settings.media
            if media is not None and media.isOpen():
                media.close()
        except Exception:
            _LOGGER.debug("Failed to close meter transport", exc_info=True)

    def disconnect(self):
        """Close association and transport. Safe if never connected."""
        with self._lock:
            try:
                try:
                    self.reader.disconnect()
                except Exception:
                    _LOGGER.debug("DLMS disconnect request failed, closing transport anyway", exc_info=True)
                self._close_transport()
            finally:
                self.connected=False
                self.connecting=False

    def reconnect(self):
        """Disconnect and connect again. Errors from connect() propagate."""
        with self._lock:
            self.disconnect()
            self.connect()

    def close(self):
        """Disconnect for good and refuse to connect again.

        Used on unload and failed setup: a late coordinator poll would otherwise
        reconnect to an address this entry no longer uses.
        """
        with self._lock:
            self._closed=True
            self.disconnect()

    def is_connected(self):
        """Last known session flag (does not probe the socket)."""
        return self.connected

    def online(self):
        return self.is_connected()

    def GetMeterValue(self,val):
        if isinstance(val, (bytes, bytearray)):
            val = GXByteBuffer(val)
        elif isinstance(val, list):
            str_ = ""
            for tmp in val:
                if str_:
                    str_ += ", "
                if isinstance(tmp, bytes):
                    str_ += GXByteBuffer.hex(tmp)
                else:
                    str_ += str(tmp)
            val = str_
        return val

    def read_item(self, obis, attr):
        """Read one OBIS attribute; connects first if needed."""
        with self._lock:
            if not self.is_connected():
                self.connect()
            obj = self.settings.client.objects.findByLN(ObjectType.NONE, obis)
            if obj is None:
                return ''
            return self.reader.read(obj, attr)

    def ReadItem(self,item,attr):
        return self.read_item(item, attr)

    def list_available_obis(self):
        """Logical names in the association view; no I/O, connect() already fetched it."""
        with self._lock:
            available = set()
            for obj in self.settings.client.objects:
                try:
                    name = obj.logicalName
                    if not isinstance(name, str):
                        continue
                    name = name.strip()
                    if name:
                        available.add(name)
                except Exception:
                    continue
            return available

    def filter_known(self, items):
        """Drop items whose OBIS is not in the association view.

        An empty or unreadable view keeps the full list, so entities are not lost.
        """
        try:
            available = self.list_available_obis()
        except Exception:
            return items
        if not available:
            return items
        return [item for item in items if item['meter_param'] in available]

    def _apply_multiplier(self, item, res):
        if 'multiplier' in item and isinstance(res, (int, float)):
            res = res * item['multiplier']
            if type(item['multiplier']) == float:
                precision = self.MultiplierToPrecision(item['multiplier'])
                res = round(res, precision)
        return res

    def read_all_data(self):
        with self._lock:
            total_list=[]
            for item in self.filter_known(self.GetDataList()):
                res=self.read_item(item['meter_param'],item['meter_attr'])
                res=self._apply_multiplier(item, res)

                item['value']=res
                if 'unit' not in item:
                    item['unit']=''

                total_list.append(item)
            return total_list

    def ReadAllDataSYNC(self):
        return self.read_all_data()

    async def ReadAllData(self):
        return self.read_all_data()

    def read_single_data(self, param):
        """Read one data item by meter_param, or None if unknown."""
        with self._lock:
            for item in self.GetDataList():
                if item['meter_param']==param:
                    res=self.read_item(item['meter_param'],item['meter_attr'])
                    res=self._apply_multiplier(item, res)

                    item['value']=res
                    if 'unit' not in item:
                        item['unit']=''
                    return item
            return None

    def ReadSingleData(self, param):
        return self.read_single_data(param)

    def read_all_config(self):
        with self._lock:
            total_list=[]
            for item in self.filter_known(self.GetMeterConfigList()):
                res=self.read_item(item['meter_param'],item['meter_attr'])
                item['value']=res
                total_list.append(item)
            return total_list

    async def ReadAllConfig(self):
        return self.read_all_config()

    def read_single_config(self, param):
        """Read one config item by meter_param, or None if unknown."""
        with self._lock:
            for item in self.GetMeterConfigList():
                if item['meter_param']==param:
                    res=self.read_item(item['meter_param'],item['meter_attr'])
                    item['value']=res
                    return item
            return None

    async def ReadSingleConfig(self, param):
        return self.read_single_config(param)

    def _load_json_file(self, filename):
        basepath = path.dirname(__file__)
        filepath = basepath + "/" + filename
        meter_data_file = open(filepath)
        try:
            return json.load(meter_data_file)
        finally:
            meter_data_file.close()

    def GetDataList(self):
        # Copies: callers change item['value'] and ['unit'].
        if self._data_list_cache is None:
            self._data_list_cache = self._load_json_file("meter_data.json")
        return [dict(item) for item in self._data_list_cache]

    def GetMeterConfigList(self):
        # Copies: callers change item['value'].
        if self._config_list_cache is None:
            self._config_list_cache = self._load_json_file("meter_param.json")
        return [dict(item) for item in self._config_list_cache]

    def MultiplierToPrecision (self,val):
        precision = 0
        while val % 1 != 0:
            val *= 10
            precision += 1
        return precision

    def get_model(self):
        return "Meter Model"

    def get_firmware_version(self):
        return "Meter FW VERSION"
