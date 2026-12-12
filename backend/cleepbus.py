#!/usr/bin/env python
# -*- coding: utf-8 -*-

import json
import time
from collections import deque
from urllib.parse import urlparse

import cleep.libs.internals.tools as Tools
from cleep import __version__ as VERSION
from cleep.common import MessageRequest, MessageResponse, PeerInfos
from cleep.core import CleepExternalBus
from cleep.exception import CommandError
from cleep.libs.configs.hostname import Hostname

# pylint: disable=E0402
from .pyrebus import PyreBus

__all__ = ["Cleepbus"]


class Cleepbus(CleepExternalBus):
    """
    Cleepbus is the external bus to communicate with other Cleep devices
    """

    MODULE_AUTHOR = "Cleep"
    MODULE_VERSION = "3.0.0"
    MODULE_CATEGORY = "APPLICATION"
    MODULE_DEPS = []
    MODULE_DESCRIPTION = "Enables communications between all your Cleep devices through your home network"
    MODULE_LONGDESCRIPTION = "Application that enables communication between devices"
    MODULE_TAGS = ["bus", "communication"]
    MODULE_URLINFO = "https://github.com/CleepDevice/cleepapp-cleepbus/"
    MODULE_URLHELP = None
    MODULE_URLSITE = None
    MODULE_URLBUGS = "https://github.com/CleepDevice/cleepapp-cleepbus/issues"

    MODULE_CONFIG_FILE = "cleepbus.conf"
    DEFAULT_CONFIG = {}

    # Timeout for inventory get_modules when building peer headers at bus start
    PEER_INFOS_MODULES_TIMEOUT = 3.0
    # How often to re-read core device info and update ZRE headers
    PEER_DEVICE_INFO_REFRESH = 5.0
    # Avoid restart storms when network flaps or $TERM repeats
    RESTART_BACKOFF = 30.0
    # Ring buffer of recent bus activity for the config/debug page
    BUS_LOG_SIZE = 20
    # Max ZRE/pipe frames to drain per _on_process tick (avoids 1 frame / pull-loop)
    PROCESS_MAX_FRAMES = 32

    def __init__(self, bootstrap, debug_enabled):
        """
        Constructor

        Args:
            bootstrap (dict): bootstrap objects
            debug_enabled (bool): flag to set debug level to logger
        """
        CleepExternalBus.__init__(self, bootstrap, debug_enabled)

        # members
        self.external_bus = PyreBus(
            self._on_message_received,
            self._on_peer_connected,
            self._on_peer_disconnected,
            Cleepbus._decode_peer_infos,
            debug_enabled,
            self.crash_report,
        )
        # peers list::
        #   {
        #       peer uuid (string): {
        #           peer_id (string): current peer identifier
        #           peer_ip (string): current peer ip
        #           ... peer infos from received infos
        #       },
        #       ...
        #   }
        self.peers = {}
        self.hostname = Hostname(self.cleep_filesystem)
        self.uuid = None
        self.__last_restart_attempt = 0.0
        self.__restart_pending = False
        # Last core device info turned into ZRE headers (see _get_peer_device_info)
        self.__peer_device_info = None
        self.__last_peer_device_info_refresh = 0.0
        # Recent activity (newest last). Entries::
        #   {ts, kind, summary, detail}
        self.__bus_log = deque(maxlen=self.BUS_LOG_SIZE)

    def _configure(self):
        """
        Configure module
        """
        self.uuid = self.get_device_uuid()

    def get_peer_infos(self):
        """
        Current peer infos to set at bus init (values must be in string format)

        Returns:
            dict: infos values (only string supported)::

            {
                uuid (string): device uuid
                version (string): installed Cleep version
                hostname (string): device hostname
                port (string): device http port
                macs (string): list of mac addresses
                ssl (string): "0" if ssl disabled, "1" otherwise
                auth (str): "1" if auth enabled, "0" otherwise
                cleepdesktop (string): "1" if device is cleepdesktop, "0" otherwise
                remoteaccess (string): JSON object of public addresses, keyed by application
                apps (string): list of installed applications
                hwmodel (string): board model
                pcbrevision (string): board pcb revision
                hwmemory (string): board memory amount
                hwaudio (string): "1" if audio on the board
                hwethernet (string): "1" if ethernet on the board
                hwwireless (string): "1" if wireless on the board
                hwrevision (string): board revision
            }

        """
        # get mac addresses
        macs = self.external_bus.get_mac_addresses()

        # get installed modules
        modules = {}
        resp = self.send_command("get_modules", "inventory", timeout=self.PEER_INFOS_MODULES_TIMEOUT)
        if not resp.error:
            modules = resp.data

        # get device hardware infos
        hardware = Tools.raspberry_pi_infos()

        # core device info → ZRE string headers (auth, remoteaccess, …)
        device_info = self._get_peer_device_info()
        self.__peer_device_info = device_info
        self.__last_peer_device_info_refresh = time.time()
        self.uuid = device_info.get("uuid") or self.uuid

        return {
            "uuid": self.uuid,
            "version": VERSION,
            "hostname": self.hostname.get_hostname(),
            "port": str(self.rpc_config.get("port", 80)),
            "ssl": "1" if self.rpc_config.get("ssl") else "0",
            "cleepdesktop": "0",
            "apps": json.dumps(list(modules.keys())),
            "macs": json.dumps(macs),
            "hwmodel": f"{hardware['model']}",
            "pcbrevision": f"{hardware['pcbrevision']}",
            "hwmemory": f"{hardware['memory']}",
            "hwaudio": "1" if hardware["audio"] else "0",
            "hwwireless": "1" if hardware["wireless"] else "0",
            "hwethernet": "1" if hardware["ethernet"] else "0",
            "hwrevision": f"{hardware['revision']}",
            **self._device_info_to_zre_headers(device_info),
        }

    @staticmethod
    def _decode_peer_infos(infos):
        """
        Decode peer infos

        It is used to transform peer connection infos to appropriate python type (all values in infos are string).

        Args:
            infos (dict): dict of decoded values

        Returns:
            PeerInfos: peer informations
        """
        peer_infos = PeerInfos()
        peer_infos.uuid = infos.get("uuid") or None
        peer_infos.hostname = infos.get("hostname", None)
        peer_infos.port = int(infos.get("port", peer_infos.port))
        peer_infos.ssl = Cleepbus._as_bool(infos.get("ssl"), peer_infos.ssl)
        peer_infos.cleepdesktop = Cleepbus._as_bool(infos.get("cleepdesktop"), peer_infos.cleepdesktop)
        peer_infos.macs = json.loads(infos.get("macs", "[]"))
        peer_infos.extra = {
            key: value for key, value in infos.items() if key not in ["uuid", "hostname", "port", "ssl", "cleepdesktop", "macs"]
        }

        return peer_infos

    @staticmethod
    def _device_info_to_zre_headers(info):
        """
        Map core peer device info to ZRE string headers.

        Args:
            info (dict): result of ``_get_peer_device_info()``

        Returns:
            dict: ZRE header name → string value
        """
        remoteaccess = info.get("remoteaccess") or {}
        if not isinstance(remoteaccess, dict):
            remoteaccess = {}
        remoteaccess = {str(name): url for name, url in remoteaccess.items() if isinstance(url, str) and url}
        return {
            "auth": "1" if info.get("auth") else "0",
            "remoteaccess": json.dumps(remoteaccess, sort_keys=True),
        }

    def _refresh_peer_headers(self, force=False):
        """
        Re-read core device info and update ZRE headers that changed.

        Args:
            force (bool): bypass refresh throttle (e.g. after remoteaccess update)
        """
        if not self.external_bus.is_running():
            return

        now = time.time()
        if not force and now - self.__last_peer_device_info_refresh < self.PEER_DEVICE_INFO_REFRESH:
            return
        self.__last_peer_device_info_refresh = now

        info = self._get_peer_device_info()
        if not force and info == self.__peer_device_info:
            return

        new_headers = self._device_info_to_zre_headers(info)
        old_headers = self._device_info_to_zre_headers(self.__peer_device_info or {})
        self.__peer_device_info = info

        for name, value in new_headers.items():
            if force or old_headers.get(name) != value:
                self.external_bus.set_header(name, value)

    @staticmethod
    def _as_bool(value, default=False):
        """
        Coerce peer-header values to bool (ZRE headers are strings).

        Replaces the former ``str2bool`` dependency. Accepts bool/int and common
        string forms (``1``/``0``, ``true``/``false``, ``yes``/``no``, …).
        """
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in ("1", "true", "t", "yes", "y", "on"):
            return True
        if text in ("0", "false", "f", "no", "n", "off", ""):
            return False
        return default

    def _on_stop(self):
        """
        Stop module
        """
        # stop bus
        self.logger.trace("Stop module requested")
        self._stop_external_bus(clear_restart=True)

    def _on_process(self):
        """
        Custom process for cleep bus: get new message on external bus.

        Must stay short: BusClient pulls internal messages after this call.
        If the pyre node signals death ($TERM / beacon gone), restart discovery.
        """
        self._refresh_peer_headers()

        if self.external_bus.is_running():
            try:
                still_running = self.external_bus.process_pending(self.PROCESS_MAX_FRAMES)
            except Exception:
                self.logger.exception("External bus poll failed unexpectedly, restarting discovery")
                still_running = False

            if not still_running:
                self.logger.warning("External bus stopped unexpectedly (discovery dead), restarting")
                self._log_bus(
                    "system",
                    "Discovery stopped unexpectedly ($TERM / empty / poll fail)",
                )
                self.__restart_pending = True
                try:
                    # Always tear down so is_running() is False (no silent zombie)
                    self._stop_external_bus()
                except Exception:
                    self.logger.exception("Error while stopping dead external bus before restart")

        if self.__restart_pending:
            self._restart_external_bus()

    def _start_external_bus(self):
        """
        Start external bus
        """
        try:
            started = self.external_bus.start(self.get_peer_infos())
        except Exception:
            self.logger.exception("Error while starting external bus")
            try:
                self.external_bus.stop()
            except Exception:
                self.logger.exception("Error while cleaning up failed external bus start")
            self.__restart_pending = True
            self._log_bus("system", "External bus start failed")
            return

        if not started:
            # Bound to loopback — discovery is useless until a real IP appears
            self.logger.warning("External bus bound to loopback, deferring start")
            try:
                self.external_bus.stop()
            except Exception:
                self.logger.exception("Error while stopping loopback external bus")
            self.__restart_pending = True
            self._log_bus("system", "External bus deferred (loopback)")
            return

        self.__restart_pending = False
        endpoint = getattr(self.external_bus, "endpoint", None)
        self._log_bus("system", "External bus started", endpoint)

    def _mark_peers_offline(self):
        """Mark all known peers offline (bus stopped; EXIT events will not arrive)."""
        for peer_infos in self.peers.values():
            peer_infos.online = False

    def _stop_external_bus(self, clear_restart=False):
        """
        Stop external bus

        Args:
            clear_restart (bool): if True, cancel a pending auto-restart (network down)
        """
        self.logger.debug("Stop external bus")
        was_running = self.external_bus.is_running()
        self.external_bus.stop()
        self._mark_peers_offline()
        if clear_restart:
            self.__restart_pending = False
        if was_running:
            self._log_bus("system", "External bus stopped")

    def _restart_external_bus(self):
        """
        Start the external bus again after an unexpected death or IP change (with backoff).
        """
        self.__restart_pending = True
        now = time.time()
        if now - self.__last_restart_attempt < self.RESTART_BACKOFF:
            self.logger.debug("External bus restart deferred (backoff %.0fs)", self.RESTART_BACKOFF)
            return

        self.__last_restart_attempt = now
        self.logger.info("Restarting external bus")
        self._log_bus("system", "Restarting external bus")
        try:
            # Always tear down (even if is_running is False after a partial start)
            self._stop_external_bus()
        except Exception:
            self.logger.exception("Error while stopping external bus before restart")

        try:
            self._start_external_bus()
        except Exception:
            self.logger.exception("Error while restarting external bus")
            self._log_bus("system", "External bus restart failed")
            # Keep pending so the next process cycle retries after backoff
            self.__restart_pending = True

    @staticmethod
    def _endpoint_ip(endpoint):
        """
        Extract host/IP from a ZRE endpoint URL (e.g. tcp://192.168.1.10:5670).

        Args:
            endpoint (str): pyre endpoint

        Returns:
            str|None: hostname/IP or None
        """
        if not endpoint:
            return None
        try:
            return urlparse(endpoint).hostname
        except Exception:
            return None

    def _find_existing_peer(self, peer_infos):
        """
        Based on specified peer_infos content mac adresses) this function tries to find an exiting peer.

        Args:
            peer_infos (PeerInfos): peer informations

        Returns:
            string: peer uuid if existing peer exists
        """
        for peer_uuid, infos in self.peers.items():
            if len(set(infos.macs) & set(peer_infos.macs)) != 0:
                # some mac addresses are identicals, we can consider it is the same peer
                return peer_uuid

        return None

    def get_peers(self):
        """
        Return all Cleep peers found on the network

        Returns:
            dict: list of peers::

            {
                peer uuid (string): {
                    peer infos formatted fields
                    online (bool): True if peer is online
                    peer_id (string): peer id. Volatile, renewed after device connection
                },
                ...
            }

        """
        peers = {}
        for peer_uuid, peer_infos in self.peers.items():
            entry = peer_infos.to_dict()
            # Promote auth from ZRE extra for gateway / Desktop catalogue
            extra = peer_infos.extra or {}
            auth_raw = extra.get("auth")
            if isinstance(auth_raw, bool):
                entry["auth"] = auth_raw
            elif auth_raw is not None:
                entry["auth"] = str(auth_raw) in ("1", "true", "True")
            else:
                entry["auth"] = False
            peers[peer_uuid] = entry
        return peers

    def _log_bus(self, kind, summary, detail=None):
        """
        Append an entry to the recent bus activity log (config page).

        Args:
            kind (str): ``in`` (inbound), ``out`` (outbound), or ``system``
            summary (str): short human-readable line
            detail (str|None): optional extra context (truncated)
        """
        if detail is not None:
            detail = str(detail)
            if len(detail) > 240:
                detail = detail[:237] + "..."
        self.__bus_log.append(
            {
                "ts": time.time(),
                "kind": kind,
                "summary": str(summary)[:200],
                "detail": detail,
            }
        )

    def get_bus_status(self):
        """
        Return Pyre connection status and recent bus activity for the config UI.

        Returns:
            dict: bus status and recent activity for the config UI::

            {
                running (bool): True if external bus is up
                restart_pending (bool): True if auto-restart is scheduled
                endpoint (str|None): ZRE TCP endpoint (tcp://ip:port)
                uuid (str): this device uuid
                hostname (str): this device hostname
                peers_online (int): online peers count
                peers_total (int): known peers count
                peers (list): compact peer rows
                    [{uuid, hostname, ip, online, cleepdesktop}, ...]
                messages (list): last BUS_LOG_SIZE activity entries, newest first
                    [{ts, kind, summary, detail}, ...]
            }

        """
        peers_rows = []
        online = 0
        for peer_uuid, peer_infos in self.peers.items():
            row = {
                "uuid": peer_uuid,
                "hostname": peer_infos.hostname,
                "ip": peer_infos.ip,
                "online": bool(peer_infos.online),
                "cleepdesktop": bool(peer_infos.cleepdesktop),
            }
            peers_rows.append(row)
            if peer_infos.online:
                online += 1
        peers_rows.sort(key=lambda p: (not p["online"], p["hostname"] or ""))

        return {
            "running": self.external_bus.is_running(),
            "restart_pending": self.__restart_pending,
            "endpoint": getattr(self.external_bus, "endpoint", None),
            "uuid": self.uuid,
            "hostname": self.hostname.get_hostname(),
            "peers_online": online,
            "peers_total": len(self.peers),
            "peers": peers_rows,
            "messages": list(reversed(self.__bus_log)),
        }

    def _on_message_received(self, peer_id, message):
        """
        Handle received message from external bus

        Args:
            peer_id (string): peer identifier
            message (MessageRequest): message from external bus

        Returns:
            MessageResponse if message is a command executed synchronously, else None.
            Inbound commands are executed asynchronously to avoid blocking the
            module/_on_process path; response is sent back to the peer by the task.
        """
        self.logger.trace("Raw message received on external bus: %s", message)
        # fill message with peer infos
        peer_infos = self._get_peer_infos_from_peer_id(peer_id)
        if not peer_infos:
            self.logger.warning('Received message from unknown peer "%s", drop it: %s', peer_id, message)
            self._log_bus("in", f"Dropped message from unknown peer {peer_id}")
            return None
        message.peer_infos = peer_infos
        self.logger.debug("Message received on external bus: %s", message)
        peer_label = peer_infos.hostname or peer_infos.uuid or peer_id
        if message.is_command():
            self._log_bus(
                "in",
                f"CMD {message.command} from {peer_label}",
                f"to={message.to}",
            )
        else:
            self._log_bus(
                "in",
                f"EVT {message.event} from {peer_label}",
            )

        if message.is_command():
            # Offload to a background task: send_command is blocking and would
            # starve the BusClient loop / ZRE poll if run inline.
            task = self.task_factory.create_task(None, self._execute_inbound_command, task_args=[message])
            task.start()
            return None

        # Header-related peer events: keep local peer cache in sync, then
        # re-inject on the internal bus for any local listeners.
        self._apply_inbound_peer_header_event(peer_infos, message)
        self.send_event(message.event, message.params, to=message.to)
        return None

    def _apply_inbound_peer_header_event(self, peer_infos, message):
        """
        Update local peer cache from inbound events that mirror ZRE headers.

        Same fields advertised in peer headers (auth, hostname, remoteaccess)
        are refreshed here so peers do not wait for a reconnect.

        Args:
            peer_infos (PeerInfos): peer that sent the event
            message (MessageRequest): inbound event

        Returns:
            bool: True when peer data was updated
        """
        if not peer_infos or not message or not message.event:
            return False

        event = message.event
        params = message.params or {}

        if event == "parameters.auth.update":
            enabled = params.get("enabled")
            if not isinstance(enabled, bool):
                return False
            if peer_infos.extra is None:
                peer_infos.extra = {}
            peer_infos.extra["auth"] = "1" if enabled else "0"
            self.logger.info(
                'Peer "%s" auth updated to %s',
                peer_infos.hostname or peer_infos.uuid,
                peer_infos.extra["auth"],
            )
            return True

        if event == "parameters.hostname.update":
            hostname = params.get("hostname")
            if not isinstance(hostname, str) or not hostname.strip():
                return False
            peer_infos.hostname = hostname.strip()
            self.logger.info(
                'Peer "%s" hostname updated to "%s"',
                peer_infos.uuid,
                peer_infos.hostname,
            )
            return True

        if event == "core.remoteaccess.update":
            urls = params.get("urls")
            if not isinstance(urls, dict):
                return False
            if peer_infos.extra is None:
                peer_infos.extra = {}
            cleaned = {str(name): url for name, url in urls.items() if isinstance(url, str) and url}
            peer_infos.extra["remoteaccess"] = json.dumps(cleaned, sort_keys=True)
            self.logger.info(
                'Peer "%s" remoteaccess updated',
                peer_infos.hostname or peer_infos.uuid,
            )
            return True

        return False

    def _inbound_command_timeout(self, message):
        """
        Compute internal timeout for an inbound peer command.

        Args:
            message (MessageRequest): inbound command

        Returns:
            float: timeout in seconds
        """
        if message.timeout is not None and message.timeout >= 5.0:
            return message.timeout - 2.0
        return 5.0

    def _execute_inbound_command(self, message):
        """
        Execute inbound peer command and whisper the response back.

        Args:
            message (MessageRequest): inbound command (peer_infos already set)
        """
        try:
            response = self.send_command(
                message.command,
                message.to,
                message.params,
                self._inbound_command_timeout(message),
            )
            if not isinstance(response, MessageResponse):
                # Robustness: wrap unexpected return types
                wrapped = MessageResponse()
                if isinstance(response, dict):
                    wrapped.fill_from_dict(response)
                else:
                    wrapped.error = True
                    wrapped.message = "Invalid command response type"
                response = wrapped

            self.external_bus._send_command_response_to_peer(message, response)
        except Exception:
            self.logger.exception(
                'Failed to execute inbound peer command "%s" for peer %s:',
                message.command,
                message.peer_infos.uuid if message.peer_infos else None,
            )
            try:
                error_response = MessageResponse(error=True, message="Inbound command execution failed")
                self.external_bus._send_command_response_to_peer(message, error_response)
            except Exception:
                self.logger.exception("Unable to send inbound command error response to peer")

    def _on_peer_connected(self, peer_id, peer_infos):
        """
        Device is connected

        Args:
            peer_id (string): peer identifier
            peer_infos (PeerInfos): peer informations (ip, port, ssl...)
        """
        if not peer_infos.uuid:
            self.logger.warning("Ignoring peer %s without uuid", peer_id)
            self._log_bus("system", f"Ignored peer without uuid: {peer_id}")
            return

        # find existing peer
        existing_peer_uuid = self._find_existing_peer(peer_infos)

        if existing_peer_uuid:
            # remove existing one
            del self.peers[existing_peer_uuid]

        # save new one
        peer_infos.online = True
        self.peers[peer_infos.uuid] = peer_infos
        self.logger.debug("Peer %s connected: %s", peer_id, str(peer_infos))
        self._log_bus(
            "system",
            f"Peer connected: {peer_infos.hostname or peer_infos.uuid}",
            f"ip={peer_infos.ip} ident={peer_id}",
        )

    def _on_peer_disconnected(self, peer_id):
        """
        Device is disconnected
        """
        self.logger.debug("Peer %s disconnected", peer_id)
        peer_infos = self._get_peer_infos_from_peer_id(peer_id)
        if not peer_infos:
            self.logger.warning('Peer "%s" is unknown', peer_id)
            self._log_bus("system", f"Unknown peer disconnected: {peer_id}")
            return

        peer_infos.online = False
        self._log_bus(
            "system",
            f"Peer disconnected: {peer_infos.hostname or peer_infos.uuid}",
            f"ident={peer_id}",
        )

    def _get_peer_infos_from_peer_id(self, peer_id):
        """
        Search in peers dict for peer_id and returns its informations

        Args:
            peer_id (string): peer identifier

        Returns:
            dict: peer informations or None
        """
        filtered = [peer for peer in self.peers.values() if peer.ident == peer_id]
        return filtered[0] if len(filtered) > 0 else None

    def on_event(self, event):
        """
        Automatically broadcast received events from internal bus to external bus

        Args:
            event (MessageRequest): event data
        """
        # handle received event and transfer it to external buf if necessary
        self.logger.debug("Received event %s", event)

        # network events to start or stop bus properly and avoid invalid ip address in pyre bus
        if event["event"] == "network.status.up" and not self.external_bus.is_running():
            self._log_bus("system", "Network up — starting external bus")
            self._start_external_bus()
            return

        if event["event"] == "network.status.down" and self.external_bus.is_running():
            self.logger.trace("Stop requested by network down event")
            self._log_bus("system", "Network down — stopping external bus")
            self._stop_external_bus(clear_restart=True)
            return

        if event["event"] == "network.status.update":
            # IP / interface change without full down/up: rebind discovery
            params = event.get("params") or {}
            new_ip = params.get("ipaddress")
            if self.external_bus.is_running():
                endpoint = getattr(self.external_bus, "endpoint", None) or ""
                # Exact host match (avoid "10.0.0.1" matching "tcp://10.0.0.15:…")
                bound_ip = self._endpoint_ip(endpoint)
                if new_ip and bound_ip and new_ip != bound_ip:
                    self.logger.info(
                        "Network IP changed to %s (endpoint was %s), restarting external bus",
                        new_ip,
                        endpoint,
                    )
                    self._log_bus(
                        "system",
                        f"IP changed to {new_ip} — restarting bus",
                        f"was {endpoint}",
                    )
                    self._restart_external_bus()
            elif new_ip and not self.__restart_pending:
                self.logger.info(
                    "Network updated with IP %s while bus stopped, starting external bus",
                    new_ip,
                )
                self._log_bus("system", f"Network updated ({new_ip}) — starting bus")
                try:
                    self._start_external_bus()
                except Exception:
                    self.logger.exception("Error while starting external bus after network update")
                    self.__restart_pending = True
            return

        if event["event"] == "core.remoteaccess.update":
            # Keep ZRE headers in sync immediately; event still propagates below
            self._refresh_peer_headers(force=True)

        if event["event"] == "parameters.auth.update":
            # Auth flag is part of peer device-info; force header refresh before broadcast
            self._refresh_peer_headers(force=True)

        if event["event"] == "parameters.hostname.update":
            # Hostname lives outside peer device-info; always refresh local cache
            params = event.get("params") or {}
            new_hostname = params.get("hostname")
            if new_hostname:
                self.hostname.hostname = new_hostname
                if self.external_bus.is_running():
                    self.external_bus.set_header("hostname", new_hostname)
                    self.logger.info('Updated ZRE hostname header to "%s"', new_hostname)

        if (not event["startup"] if "startup" in event else True) and (event["propagate"] if "propagate" in event else False):
            # broadcast events to external bus that are allowed to go outside of the device
            if not self.external_bus.is_running():
                self.logger.debug("Dropping propagate event %s: external bus not running", event.get("event"))
                return
            message = MessageRequest()
            message.event = event.get("event")
            message.params = event.get("params")
            message.sender = event.get("sender")
            event_name = event.get("event") or "?"
            sender = event.get("sender") or "?"
            self._log_bus("out", f"EVT {event_name} (broadcast)", f"sender={sender}")
            self.external_bus.send_message(message)

        else:
            # drop current event
            self.logger.debug("Received event %s dropped", event["event"])

    def _send_command_to_peer(self, command, to, peer_uuid, params=None, timeout=8.0, manual_response=None):
        """
        Send command to specified peer

        Args:
            command (string): command name
            to (string): module name to send command to
            peer_uuid (string): peer uuid to send command to
            params (dict): command parameters. Default None
            timeout (float): command timeout. Should be greater than 3.0 seconds. Default 8.0
            manual_response (function): function to call after command response was received
        """
        if isinstance(timeout, int):
            timeout = float(timeout)

        # check parameters
        self._check_parameters(
            [
                {"name": "command", "type": str, "value": command},
                {"name": "to", "type": str, "value": to},
                {"name": "peer_uuid", "type": str, "value": peer_uuid},
                {
                    "name": "peer_uuid",
                    "type": str,
                    "value": peer_uuid,
                    "validator": lambda val: val in self.peers,
                    "message": f'Specified peer "{peer_uuid}" does not exist',
                },
                {
                    "name": "peer_uuid",
                    "type": str,
                    "value": peer_uuid,
                    "validator": lambda val: self.peers[val].online,
                    "message": f'Specified peer "{peer_uuid}" is not online',
                },
                {"name": "params", "type": dict, "value": params, "none": True},
                {
                    "name": "timeout",
                    "type": float,
                    "value": timeout,
                    "validator": lambda val: val > 3.0,
                    "message": "Timeout must be greater than 3.0 seconds",
                },
            ]
        )

        if not self.external_bus.is_running():
            raise CommandError("External bus is not running")

        # prepare message
        message = MessageRequest()
        message.to = to
        message.command = command
        message.params = params
        message.peer_infos = self.peers[peer_uuid]
        message.timeout = timeout

        peer_label = message.peer_infos.hostname or peer_uuid
        self._log_bus("out", f"CMD {command} to {peer_label}", f"module={to}")
        self.external_bus.send_message(message, timeout, manual_response)

    def _send_event_to_peer(self, event_name, peer_uuid, params=None):
        """
        Send event to specified peer through external bus implementation

        Args:
            event_name (string): event name
            peer_uuid (string): peer uuid
            params (dict): event parameters. Default None
        """
        self._check_parameters(
            [
                {"name": "event_name", "type": str, "value": event_name},
                {"name": "peer_uuid", "type": str, "value": peer_uuid},
                {
                    "name": "peer_uuid",
                    "type": str,
                    "value": peer_uuid,
                    "validator": lambda val: val in self.peers,
                    "message": f'Specified peer "{peer_uuid}" does not exist',
                },
                {
                    "name": "peer_uuid",
                    "type": str,
                    "value": peer_uuid,
                    "validator": lambda val: self.peers[val].online,
                    "message": f'Specified peer "{peer_uuid}" is not online',
                },
                {"name": "params", "type": dict, "value": params, "none": True},
            ]
        )

        if not self.external_bus.is_running():
            raise CommandError("External bus is not running")

        # prepare message
        message = MessageRequest()
        message.event = event_name
        message.params = params
        message.peer_infos = self.peers[peer_uuid]

        peer_label = message.peer_infos.hostname or peer_uuid
        self._log_bus("out", f"EVT {event_name} to {peer_label}")
        self.external_bus.send_message(message)
