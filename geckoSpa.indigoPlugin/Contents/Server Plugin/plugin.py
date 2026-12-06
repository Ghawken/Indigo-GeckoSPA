#! /usr/bin/env python2.6
# -*- coding: utf-8 -*-

"""
Gecko Spa Plugin
"""

import time as t
import datetime
import sys
import logging
import asyncio
import traceback
import geckolib
from os import path
from geckolib import GeckoAsyncSpaMan, GeckoSpaEvent, GeckoConstants
from geckolib.spa_state import GeckoSpaState
from config import Config
import threading
import builtins
from threading import Thread
import human_readable
import platform
import queue

try:
    import indigo
except:
    pass
# Pycharm debugging
try:
    import pydevd_pycharm
    pydevd_pycharm.settrace('localhost', port=5678, stdoutToServer=True, stderrToServer=True, suspend=False)
except:
    pass
CLIENT_ID = "a2d936db-1123-eaed-82bc-b4225fa99739"

# Seconds to wait for a single spa command (set mode, turn on, etc.) to complete.
COMMAND_TIMEOUT = 15

# Pump mode names saved in actions by plugin versions using geckolib 0.4.x.
LEGACY_PUMP_MODES = {"HIGH": "HI", "LOW": "LO"}

# geckolib sensor accessor tag -> main spa device state.
SENSOR_STATES = {
    "CP": "circulating_pump_on",
    "O3": "ozone_on",
    "Heating": "heating",
    "SwmActive": "smart_winter_active",
    "SwmRisk": "smart_winter_risk",
    "Clean": "filter_clean_active",
    "Purge": "filter_purge_active",
}

# geckolib GeckoReminderType name -> main spa device state (days until due).
REMINDER_STATES = {
    "RINSE_FILTER": "reminder_rinse_filter_days",
    "CLEAN_FILTER": "reminder_clean_filter_days",
    "CHANGE_WATER": "reminder_change_water_days",
    "CHECK_SPA": "reminder_check_spa_days",
}

# Indigo deviceTypeId -> label used for shared_data keys and log messages.
ONOFF_DEVICE_TYPES = {
    "geckoSpaPump": "Pump",
    "geckoSpaBlower": "Blower",
    "geckoSpaLight": "Light",
    "geckoSpaEco": "EcoMode",
}

_LOGGER = logging.getLogger("Plugin.SpaMan")
_LOGGER.setLevel(logging.INFO)


def _sender_tag(sender):
    """Best-effort identifier for an observer sender.

    Accessors have .tag, facade objects (pumps, water care...) have .key/.name;
    some have neither, so never assume.
    """
    for attr in ("tag", "key", "name"):
        value = getattr(sender, attr, None)
        if value:
            return str(value)
    return type(sender).__name__


# geckolib 1.x gives the initial status-block download (27 UDP segments relayed over
# the in.touch RF link) PROTOCOL_TIMEOUT_IN_SECONDS * 3 in total: 12s by default.
# 0.4.20 allowed up to ~40s (10 retries x 4s).  On this spa downloads take 4-8s when
# they work, so 12s fails whenever a segment or two is lost.  10s gives the download
# 30s (and reminders/pings 10s).  It only changes how long geckolib waits before
# giving up; replies are still handled as soon as they arrive.
PROTOCOL_TIMEOUT_IN_SECONDS = 10


def tune_geckolib():
    """Apply PROTOCOL_TIMEOUT_IN_SECONDS to geckolib's active and idle configs."""
    try:
        from geckolib import config as gecko_config
        for config_class in (gecko_config._GeckoActiveConfig, gecko_config._GeckoIdleConfig):
            config_class.PROTOCOL_TIMEOUT_IN_SECONDS = PROTOCOL_TIMEOUT_IN_SECONDS
        gecko_config.GeckoConfig.PROTOCOL_TIMEOUT_IN_SECONDS = PROTOCOL_TIMEOUT_IN_SECONDS
        _LOGGER.info(f"geckolib protocol timeout set to {PROTOCOL_TIMEOUT_IN_SECONDS}s.")
    except Exception:
        _LOGGER.warning("Could not adjust geckolib protocol timeout; using library default.", exc_info=True)


################################################################################
class IndigoLogHandler(logging.Handler):
    def __init__(self, display_name, level=logging.NOTSET):
        super().__init__(level)
        self.displayName = display_name

    def emit(self, record):
        """ not used by this class; must be called independently by indigo """
        logmessage = ""
        try:
            levelno = int(record.levelno)
            is_error = False
            is_exception = False
            if self.level <= levelno:  ## should display this..
                if record.exc_info !=None:
                    is_exception = True
                if levelno == 5:	# 5
                    logmessage = '({}:{}:{}): {}'.format(path.basename(record.pathname), record.funcName, record.lineno, record.getMessage())
                elif levelno == logging.DEBUG:	# 10
                    logmessage = '({}:{}:{}): {}'.format(path.basename(record.pathname), record.funcName, record.lineno, record.getMessage())
                elif levelno == logging.INFO:		# 20
                    logmessage = record.getMessage()
                elif levelno == logging.WARNING:	# 30
                    logmessage = record.getMessage()
                elif levelno == logging.ERROR:		# 40
                    logmessage = '({}: Function: {}  line: {}):    Error :  Message : {}'.format(path.basename(record.pathname), record.funcName, record.lineno, record.getMessage())
                    is_error = True
                if is_exception:
                    logmessage = '({}: Function: {}  line: {}):    Exception :  Message : {}'.format(path.basename(record.pathname), record.funcName, record.lineno, record.getMessage())
                    indigo.server.log(message=logmessage, type=self.displayName, isError=is_error, level=levelno)
                    if record.exc_info !=None:
                        etype,value,tb = record.exc_info
                        tb_string = "".join(traceback.format_tb(tb))
                        indigo.server.log(f"Traceback:\n{tb_string}", type=self.displayName, isError=is_error, level=levelno)
                        indigo.server.log(f"Error in plugin execution:\n\n{traceback.format_exc(30)}", type=self.displayName, isError=is_error, level=levelno)
                    indigo.server.log(f"\nExc_info: {record.exc_info} \nExc_Text: {record.exc_text} \nStack_info: {record.stack_info}",type=self.displayName, isError=is_error, level=levelno)
                    return
                indigo.server.log(message=logmessage, type=self.displayName, isError=is_error, level=levelno)
        except Exception as ex:
            indigo.server.log(f"Error in Logging: {ex}",type=self.displayName, isError=is_error, level=levelno)

################################################################################
class pluginSpa(GeckoAsyncSpaMan, Thread):
    """Runs geckolib on its own asyncio event loop in a dedicated thread.

    Indigo calls the plugin from ordinary threads, so:
      * Anything that changes the spa must go through run_command(), which hands
        the work to self.loop with asyncio.run_coroutine_threadsafe().
      * Observer callbacks run on the loop thread and pass updates back to Indigo
        through plugin.enqueue_update() (a thread-safe queue.Queue).
    """

    RECONNECT_DELAY = 10            # seconds between connection attempts
    LOCATE_TIMEOUT = 60             # seconds to wait for spa discovery
    CONNECT_TIMEOUT = 300           # seconds to wait for the facade after locating
    SUPERVISE_INTERVAL = 30         # seconds between connection health checks
    NO_FACADE_RECONNECT = 300       # rebuild the connection if the facade is gone this long
    QUICK_RETRY_DELAY = 15          # seconds before retrying a failed connect ourselves
    PING_SUMMARY_INTERVAL = 600     # seconds between ping summary lines in the debug log
    QUICK_RETRY_MAX = 3             # consecutive quick retries before leaving it to geckolib's watchdog (120s)

    def __init__(self, plugin):
        _LOGGER.debug("PluginSpa Class init called")
        Thread.__init__(self, name="GeckoSpaLoop", daemon=True)
        GeckoAsyncSpaMan.__init__(self, CLIENT_ID)
        self.plugin = plugin
        self._config = Config()
        self._can_use_facade = False
        self.shared_data = {}
        self.loop = asyncio.new_event_loop()
        self.data_lock = threading.Lock()
        self._stop_event = None             # asyncio.Event, created on the loop
        self._loop_ready = threading.Event()
        self._quick_retry_task = None
        self._quick_retries = 0
        self._download_started = None
        self._pings_answered = 0
        self._pings_missed = 0
        self._ping_summary_at = t.monotonic()
        tune_geckolib()

    ############################################################################
    # Thread / loop lifecycle

    def run(self):
        _LOGGER.debug("Spa loop thread running.")
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._async_main())
        except Exception:
            _LOGGER.exception("Spa loop thread exited with an exception.")
        finally:
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            finally:
                self.loop.close()
            _LOGGER.debug("Spa loop thread finished.")

    def stop(self, timeout=10):
        """Stop the loop thread.  Called from an Indigo thread (plugin shutdown)."""
        if not self.is_alive():
            return
        if not self._loop_ready.wait(2):
            return
        self.loop.call_soon_threadsafe(self._stop_event.set)
        self.join(timeout)
        if self.is_alive():
            _LOGGER.warning(f"Spa loop thread did not stop within {timeout} seconds.")

    @property
    def is_connected(self):
        return self._can_use_facade and self.facade is not None

    async def _async_main(self):
        self._stop_event = asyncio.Event()
        self._loop_ready.set()
        while not self._stop_event.is_set():
            try:
                async with self:
                    if await self._async_connect():
                        await self._async_supervise()
            except asyncio.TimeoutError:
                _LOGGER.warning("Timed out connecting to the spa.  Restarting the connection.")
            except Exception:
                _LOGGER.exception("Exception in spa connection.  Will retry.")
            self._can_use_facade = False
            if not self._stop_event.is_set():
                await self._sleep_unless_stopped(self.RECONNECT_DELAY)

    async def _sleep_unless_stopped(self, seconds):
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def __aenter__(self):
        await GeckoAsyncSpaMan.__aenter__(self)
        await self.async_set_spa_info(
            self._config.spa_address, self._config.spa_id, self._config.spa_name
        )
        return self

    async def __aexit__(self, *exc_info):
        self._can_use_facade = False
        if self._quick_retry_task is not None:
            self._quick_retry_task.cancel()
            self._quick_retry_task = None
        try:
            # Close the facade and spa transports before the library cancels its tasks.
            await self.async_reset()
        except Exception:
            _LOGGER.debug("Exception resetting spa manager on exit", exc_info=True)
        return await GeckoAsyncSpaMan.__aexit__(self, *exc_info)

    async def _async_connect(self) -> bool:
        """Locate the spa and connect.  Returns True once the facade is ready."""
        _LOGGER.debug("Locating spa...")
        await asyncio.wait_for(self.wait_for_descriptors(), timeout=self.LOCATE_TIMEOUT)
        if not self.spa_descriptors:
            _LOGGER.info("There were no spas found on your network currently.  Will retry.")
            return False

        spa_descriptor = self.spa_descriptors[0]
        _LOGGER.info(f"Connecting to {spa_descriptor.name} at {spa_descriptor.ipaddress} ...")
        await self.async_set_spa_info(
            spa_descriptor.ipaddress,
            spa_descriptor.identifier_as_string,
            spa_descriptor.name,
        )
        if not await asyncio.wait_for(self.wait_for_facade(), timeout=self.CONNECT_TIMEOUT):
            _LOGGER.info(f"Could not connect to {spa_descriptor.name}.  Will retry.")
            return False
        _LOGGER.info(f"Connected to {spa_descriptor.name}.")
        return True

    async def _async_supervise(self):
        """Run until stopped.

        geckolib reconnects by itself after most faults.  If the facade stays gone
        for NO_FACADE_RECONNECT seconds, return so _async_main rebuilds everything.
        """
        lost_since = None
        while not self._stop_event.is_set():
            await self._sleep_unless_stopped(self.SUPERVISE_INTERVAL)
            if self.facade is not None:
                if lost_since is not None:
                    _LOGGER.info("Spa connection recovered.")
                lost_since = None
                continue
            now = t.monotonic()
            if lost_since is None:
                lost_since = now
                _LOGGER.info(f"Spa connection lost ({self.spa_state}).  Waiting for it to recover...")
            elif now - lost_since > self.NO_FACADE_RECONNECT:
                _LOGGER.warning("Spa connection has not recovered.  Reconnecting.")
                return

    ############################################################################
    # Commands (called from Indigo threads)

    def run_command(self, description, factory):
        """Run factory(facade) on the spa loop without blocking the caller.

        factory receives the *current* facade on the loop thread and returns the
        coroutine to await, e.g. ``lambda facade: facade.pumps[0].async_turn_on()``.
        Resolving the device there (rather than in the Indigo thread) means a
        reconnect between queueing and running cannot leave us holding a stale
        object.  The result (success / failure) is logged when it completes.
        """
        if not self.is_alive() or not self._loop_ready.is_set():
            _LOGGER.warning(f"Not connected to spa.  Cannot send {description}.")
            return None
        future = asyncio.run_coroutine_threadsafe(
            self._async_run_command(factory), self.loop
        )
        future.add_done_callback(lambda f: self._command_done(description, f))
        return future

    async def _async_run_command(self, factory):
        facade = self.facade
        if facade is None or not self._can_use_facade:
            raise ConnectionError("spa is not connected")
        await asyncio.wait_for(factory(facade), timeout=COMMAND_TIMEOUT)

    @staticmethod
    def _command_done(description, future):
        if future.cancelled():
            _LOGGER.warning(f"Send {description} cancelled.")
            return
        error = future.exception()
        if error is None:
            _LOGGER.info(f"Sent {description}")
        elif isinstance(error, asyncio.TimeoutError):
            _LOGGER.error(f"Send {description} failed: spa did not respond within {COMMAND_TIMEOUT} seconds.")
        else:
            _LOGGER.error(f"Send {description} failed: {error!r}")

    ############################################################################
    # Events and observers (run on the loop thread)

    async def handle_event(self, event: GeckoSpaEvent, **kwargs) -> None:
        if event in (GeckoSpaEvent.RUNNING_PING_RECEIVED, GeckoSpaEvent.RUNNING_PING_MISSED):
            self._count_ping(event, kwargs)
            return
        _LOGGER.debug(f"{event}: {kwargs}")
        if event == GeckoSpaEvent.CONNECTION_INITIAL_DATA_BLOCK_REQUEST:
            self._download_started = t.monotonic()
        elif event == GeckoSpaEvent.CONNECTION_SPA_COMPLETE and self._download_started:
            _LOGGER.info(f"Spa status downloaded in {t.monotonic() - self._download_started:.1f}s.")
            self._download_started = None
        elif event == GeckoSpaEvent.CONNECTION_PROTOCOL_RETRY_TIME_EXCEEDED and self._download_started:
            _LOGGER.warning(
                f"Spa status download gave up after {t.monotonic() - self._download_started:.1f}s "
                f"(limit {PROTOCOL_TIMEOUT_IN_SECONDS * 3}s).  The in.touch radio link may be dropping packets."
            )
            self._download_started = None
        elif event == GeckoSpaEvent.CLIENT_FACADE_IS_READY:
            _LOGGER.info("Facade is ready. Waiting for devices to be initialized.")
            await self._wait_for_devices()
            _LOGGER.info("Devices are initialized. Setting up observers.")
            self.setup_observers()
            self._can_use_facade = True
            self._quick_retries = 0
        elif event == GeckoSpaEvent.CLIENT_FACADE_TEARDOWN:
            self._can_use_facade = False
        elif event == GeckoSpaEvent.CONNECTION_FINISHED and kwargs.get("facade") is None:
            self._schedule_quick_retry()

    def _count_ping(self, event, kwargs):
        """geckolib pings the in.touch module every 2s (it stops pushing changes without
        that).  Count the replies instead of logging each one; log misses as they happen."""
        if event == GeckoSpaEvent.RUNNING_PING_RECEIVED:
            self._pings_answered += 1
        else:
            self._pings_missed += 1
            _LOGGER.debug(f"Ping missed (last answered {kwargs.get('last_ping_at')}).")
        if t.monotonic() - self._ping_summary_at >= self.PING_SUMMARY_INTERVAL:
            _LOGGER.debug(
                f"Pings in the last {self.PING_SUMMARY_INTERVAL // 60} minutes: "
                f"{self._pings_answered} answered, {self._pings_missed} missed."
            )
            self._pings_answered = self._pings_missed = 0
            self._ping_summary_at = t.monotonic()

    def _schedule_quick_retry(self):
        """After a failed connect, retry sooner than geckolib's 120s watchdog.

        Runs as our own task: resetting from inside the library's connect task
        would cancel the task doing the reset.
        """
        if self._quick_retries >= self.QUICK_RETRY_MAX:
            _LOGGER.info(
                f"Spa connection failed {self._quick_retries} times in a row.  "
                "Leaving further retries to geckolib (every 2 minutes)."
            )
            return
        if self._quick_retry_task is not None and not self._quick_retry_task.done():
            return
        self._quick_retries += 1
        self._quick_retry_task = asyncio.get_running_loop().create_task(self._quick_retry())

    async def _quick_retry(self):
        await asyncio.sleep(self.QUICK_RETRY_DELAY)
        if self.facade is not None or self._stop_event.is_set():
            return
        _LOGGER.info(
            f"Spa connection failed.  Retrying ({self._quick_retries}/{self.QUICK_RETRY_MAX})..."
        )
        try:
            await self.async_reset()   # back to IDLE: geckolib locates and connects again
        except Exception:
            _LOGGER.debug("Exception during quick retry reset", exc_info=True)

    async def _wait_for_devices(self, timeout=10):
        # Pumps are populated as the facade loads; don't wait forever for a spa with none.
        for _ in range(int(timeout / 0.1)):
            if self.facade is None or self.facade.pumps:
                return
            await asyncio.sleep(0.1)
        _LOGGER.debug(f"No pumps reported after {timeout} seconds.  Continuing.")

    def _watch(self, item, callback, *args):
        """Register an observer that can never raise back into geckolib.

        An exception in an observer propagates into the library's update loops
        and stops them for the rest of the session.
        """
        def observer(sender, old_value, new_value):
            try:
                callback(*args, item, sender, old_value, new_value)
            except Exception:
                _LOGGER.exception(f"Error handling change from {_sender_tag(sender)}")

        item.watch(observer)

    def setup_observers(self):
        facade = self.facade
        if facade is None:
            return
        try:
            onoff_items = [
                ("geckoSpaPump", facade.pumps),
                ("geckoSpaBlower", facade.blowers),
                ("geckoSpaLight", facade.lights),
                ("geckoSpaEco", [facade.eco_mode]),
            ]
            for device_type, items in onoff_items:
                for item in items:
                    if item is not None:
                        _LOGGER.debug(f"Registering observer for {ONOFF_DEVICE_TYPES[device_type]}: {item}")
                        self._watch(item, self._on_onoff_changed, device_type)

            value_items = [
                ("Sensor", facade.sensors),
                ("BinarySensor", facade.binary_sensors),
                ("WaterHeater", [facade.water_heater]),
                ("WaterCare", [facade.water_care]),
                ("Keypad", [facade.keypad]),
                ("ErrorSensor", [facade.error_sensor]),
            ]
            for prefix, items in value_items:
                for item in items:
                    if item is not None:
                        _LOGGER.debug(f"Registering observer for {prefix}: {item}")
                        self._watch(item, self._on_value_changed, prefix)
        except Exception:
            _LOGGER.exception("Exception setting up observers")
        _LOGGER.info("All observers have been set up.")

    def _on_onoff_changed(self, device_type, item, sender, old_value, new_value):
        """A pump, blower, light or eco mode changed.

        Report item.is_on rather than interpreting new_value: the raw values
        differ by device and library version (OFF/LO/HI, ON/OFF, True/False, 0-100).
        """
        label = ONOFF_DEVICE_TYPES[device_type]
        tag = _sender_tag(sender)
        _LOGGER.debug(f"{label} {item.key} ({tag}) changed from {old_value} to {new_value}")
        self.plugin.enqueue_update({
            'type': 'onoff_changed',
            'deviceTypeId': device_type,
            'key': item.key,
            'new_value': bool(item.is_on),
            'mode': str(item.mode) if device_type == "geckoSpaPump" else None,
            'spa_in_use': self._spa_in_use(),
        })
        with self.data_lock:
            self.shared_data[f"{label}.{tag}"] = new_value

    def _on_value_changed(self, prefix, item, sender, old_value, new_value):
        tag = _sender_tag(sender)
        _LOGGER.debug(f"{prefix} {tag} changed from {old_value} to {new_value}")
        with self.data_lock:
            self.shared_data[f"{prefix}.{tag}"] = new_value

    def _spa_in_use(self):
        """geckolib's Spa In Use: any pump, blower or light switched on by a user
        (keypad, app or plugin).  Read from the user-demand values, so filter and
        circulation cycles don't count."""
        sensor = getattr(self.facade, "spa_in_use_sensor", None)
        return bool(sensor.is_on) if sensor is not None else None

    def get_shared_data(self):
        with self.data_lock:
            return self.shared_data.copy()

    def log_details(self):
        facade = self.facade
        if facade is None:
            _LOGGER.info("Not connected to a spa.")
            return
        spa = facade.spa
        lines = [
            f"SpaPackStruct.xml revision {spa.revision}",
            f"intouch version EN {spa.intouch_version_en}",
            f"intouch version CO {spa.intouch_version_co}",
            f"Spa pack {spa.pack} {spa.version}",
            f"Low level configuration # {spa.config_number}",
            f"Config version {spa.config_version}",
            f"Log version {spa.log_version}",
            f"Pack type {spa.pack_type}",
            f"Geckolib version {geckolib.__version__}",
            "",
            f"{facade.name} is ready",
            f"{facade.water_heater}",
        ]
        for pump in facade.pumps:
            lines.append(f"{pump}  [key {pump.key}, modes {pump.modes}]")
        for blower in facade.blowers:
            lines.append(f"{blower}  [key {blower.key}]")
        for light in facade.lights:
            lines.append(f"{light}  [key {light.key}]")
        for reminder in facade.reminders_manager.reminders:
            lines.append(f"{reminder}")
        lines.append(f"{facade.water_care}")
        for sensor in [*facade.sensors, *facade.binary_sensors]:
            lines.append(f"{sensor}")
        lines.append(f"{facade.eco_mode}")
        for line in lines:
            _LOGGER.info(line)


class Plugin(indigo.PluginBase):
    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs):
        indigo.PluginBase.__init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs)
        #self.logger.setLevel(logging.DEBUG)
        try:
            self.logLevel = int(self.pluginPrefs.get("showDebugLevel",20))
            self.fileloglevel = int(self.pluginPrefs["showDebugFileLevel"])
        except:
            self.logLevel = logging.INFO
            self.fileloglevel = logging.DEBUG

        #self.logger.error(f"{self.logLevel=}\n{self.fileloglevel=}")
       # self.logger.error(f"{pluginPrefs=}")

        self.logger.removeHandler(self.indigo_log_handler)

        self.indigo_log_handler = IndigoLogHandler(pluginDisplayName, logging.INFO)
        ifmt = logging.Formatter("%(message)s")
        self.indigo_log_handler.setFormatter(ifmt)

        self.logger.addHandler(self.indigo_log_handler)

        pfmt = logging.Formatter('%(asctime)s.%(msecs)03d\t%(levelname)s\t%(name)s.%(funcName)s:\t%(message)s', datefmt='%Y-%m-%d %H:%M:%S')
        self.plugin_file_handler.setFormatter(pfmt)
        self.plugin_file_handler.setLevel(self.fileloglevel)
        logging.getLogger("geckolib").addHandler(self.plugin_file_handler)
        # Status block download detail (segments received / timeouts) for diagnosing
        # connection failures.  Low volume: only logs while a block is being fetched.
        logging.getLogger("geckolib.driver.async_spastruct").setLevel(logging.DEBUG)

        self._LOGGER = logging.getLogger("Plugin.SpaMan")
        self._LOGGER.setLevel(self.logLevel)
        self.indigo_log_handler.setLevel(self.logLevel)

        self.logger.debug(u"Initializing Gecko Spa plugin.")

        self.heater_timer = None
        self.myspa = pluginSpa(self)
        self.update_queue = queue.Queue()
        self.spa_descriptors = None
        self.spaFacade = None
        self.spa_list = []
        self.timeOutCount = 0
       # self.debug = False #self.pluginPrefs.get('showDebugInfo', False)
        #self.debugLevel = self.pluginPrefs.get('showDebugLevel', "1")
        self.deviceNeedsUpdated = ''
        self.prefServerTimeout = int(self.pluginPrefs.get('configMenuServerTimeout', "15"))
        self.configUpdaterInterval = self.pluginPrefs.get('configUpdaterInterval', 24)
        self.configUpdaterForceUpdate = self.pluginPrefs.get('configUpdaterForceUpdate', False)

        system_version, product_version, longer_name = self.get_macos_version()
        self.logger.info("{0:=^130}".format(" Initializing New Plugin Session "))
        self.logger.info("{0:<30} {1}".format("Plugin name:", pluginDisplayName))
        self.logger.info("{0:<30} {1}".format("Plugin version:", pluginVersion))
        self.logger.info("{0:<30} {1}".format("Plugin ID:", pluginId))
        self.logger.info("{0:<30} {1}".format("Indigo version:", indigo.server.version))
        self.logger.info("{0:<30} {1}".format("System version:", f"{system_version} {longer_name}" ))
        self.logger.info("{0:<30} {1}".format("Product version:", product_version))
        self.logger.info("{0:<30} {1}".format("Silicon version:", str(platform.machine()) ))
        self.logger.info("{0:<30} {1}".format("Geckolib Library version:", str(geckolib.__version__)))
        self.logger.info("{0:<30} {1}".format("Python version:", sys.version.replace('\n', '')))
        self.logger.info("{0:<30} {1}".format("Python Directory:", sys.prefix.replace('\n', '')))
        self.logger.info("{0:=^130}".format(" Plugin Session Initialized "))
        self.logger.info("")
        self.pluginprefDirectory = '{}/Preferences/Plugins/com.GlennNZ.indigoplugin.geckoSpa'.format(indigo.server.getInstallFolderPath())
    def get_macos_version(self):
        try:
            version, _, _ = platform.mac_ver()
            longer_version = platform.platform()
            self.logger.debug(f"{version}")
            longer_name = self.get_macos_marketing_name(version)
            return version, longer_version, longer_name
        except:
            self.logger.debug("Exception:",exc_info=True)
            return "","",""

    def get_macos_marketing_name(self, version: str) -> str:
        """Return the marketing name for a given macOS version number."""
        versions = {
            "10.0": "Cheetah",
            "10.1": "Puma",
            "10.2": "Jaguar",
            "10.3": "Panther",
            "10.4": "Tiger",
            "10.5": "Leopard",
            "10.6": "Snow Leopard",
            "10.7": "Lion",
            "10.8": "Mountain Lion",
            "10.9": "Mavericks",
            "10.10": "Yosemite",
            "10.11": "El Capitan",
            "10.12": "Sierra",
            "10.13": "High Sierra",
            "10.14": "Mojave",
            "10.15": "Catalina",
            "11": "Big Sur",  # Just use the major version number for macOS 11+
            "12": "Monterey",
            "13": "Ventura",
            "14": "Sonoma",
            "15": "Sequoia"
        }
        major_version_parts = version.split(".")
        # If the version is "11" or later, use only the first number as the key
        if int(major_version_parts[0]) >= 11:
            major_version = major_version_parts[0]
        # For macOS "10.x" versions, use the first two numbers as the key
        else:
            major_version = ".".join(major_version_parts[:2])
        self.logger.debug(f"Major Version== {major_version}")
        return versions.get(major_version, f"Unknown macOS version for {version}")
    def validateDeviceConfigUi(self, values_dict, type_id, dev_id):
        return (True, values_dict)

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        self.logger.debug(f"closedPrefsConfigUi() method called.")

        if userCancelled:
            self.logger.debug(u"User prefs dialog cancelled.")

        if not userCancelled:
            #self.debugLevel = valuesDict.get('showDebugLevel', "10")
            self.logger.debug(u"User prefs saved.")
            self.logLevel = int(valuesDict.get("showDebugLevel", '20'))
            self.fileloglevel = int(valuesDict.get("showDebugFileLevel", '5'))
            self.logger.debug(f"{self.logLevel=}\n{self.fileloglevel=}")

            self.indigo_log_handler.setLevel(self.logLevel)
            self.plugin_file_handler.setLevel(self.fileloglevel)
            self._LOGGER.setLevel(self.logLevel)

            self.logger.debug(u"logLevel = " + str(self.logLevel))
            self.logger.debug(u"User prefs saved.")

        return True

    # Start 'em up.
    def deviceStartComm(self, dev):
        self.logger.debug(u"deviceStartComm() method called.  Connecting Spa.")

        dev.stateListOrDisplayStateIdChanged()  # update  from device.xml info if changed

        if dev.deviceTypeId == "geckoSpaDevice":
            updatedStates = [
                {'key': 'deviceIsOnline', 'value': True},
                {'key': 'deviceStatus', 'value': "Starting Up"},
                {'key': 'Master_Heater', 'value': False},
                {'key': 'spa_in_use', 'value': False},
                {'key': 'master_heater_timeON', 'value': "unknown"}
             #   {'key': 'master_heater_timeON_timer', 'value': 0},

            ]
            dev.updateStatesOnServer(updatedStates)
            self.connectSpa()

    def createDevices(self, valuesDict, typeId, devId):
        self.logger.info("Create Spa Linked Device Group if not already existing..")
        self.logger.debug(f"{valuesDict}\n  and {typeId}\n  and {devId}\n")

        facade = self.myspa.facade if self.myspa is not None else None
        if facade is None:
            self.logger.info("Not connected.  Cannot create devices.... yet.... ")
            return
        mainspadevice = indigo.devices[devId]

        # (deviceTypeId, geckolib object, index, device name, description, ui label)
        children = []
        for index, pump in enumerate(facade.pumps):
            children.append(("geckoSpaPump", pump, index, f"Spa Pump {pump.key}", "Spa Pump", f"Spa Pump {pump.key}"))
        for index, blower in enumerate(facade.blowers):
            children.append(("geckoSpaBlower", blower, index, f"Spa Blower {blower.key}", "Spa Blower", f"Spa Blower {index + 1}"))
        for index, light in enumerate(facade.lights):
            children.append(("geckoSpaLight", light, index, f"Spa Light {index + 1}", "Spa Light", f"Spa Light {index + 1}"))
        if facade.eco_mode is not None:
            children.append(("geckoSpaEco", facade.eco_mode, 0, "Spa EcoMode 1", "Spa EcoMode", "Spa EcoMode"))

        first_device_id = None
        for device_type, item, index, base_name, description, ui_label in children:
            self.logger.debug(f"### Found {item} (key {item.key}) ####")
            props_dict = {
                "member_of_device_group": True,
                "linkedPrimaryIndigoDevice": mainspadevice.name,
                # ui_key holds the geckolib key ("P1", "BL", "LI"...), which is how
                # child devices are matched to the spa.  It is stable across geckolib versions.
                "ui_key": str(item.key),
                "keypad_button": str(getattr(item, "_keypad_button", "")),
                "device_number": index,
            }
            if device_type == "geckoSpaPump":
                props_dict["modes"] = str(item.modes)

            create_args = dict(
                deviceTypeId=device_type,
                address=mainspadevice.address,
                name=self._unique_device_name(base_name),
                folder=mainspadevice.folderId,
                description=description,
                props=props_dict,
            )
            if first_device_id is not None:
                create_args["groupWithDevice"] = first_device_id
            new_device = indigo.device.create(indigo.kProtocol.Plugin, **create_args)
            if first_device_id is None:
                first_device_id = new_device.id

            new_device = indigo.devices[new_device.id]  # Refresh so groupWithDevice isn't removed
            new_device.subType = indigo.kRelayDeviceSubType.Switch + ",ui=" + ui_label
            new_device.replaceOnServer()

        if first_device_id is not None:
            self.logger.debug(indigo.device.getGroupList(first_device_id))
        self.logger.info(f"Created {len(children)} spa devices.")

    @staticmethod
    def _unique_device_name(base_name):
        name = base_name
        count = 1
        while name in indigo.devices:
            name = f"{base_name}_{count}"
            count += 1
        return name

    # Shut 'em down.
    def deviceStopComm(self, dev):
        self.logger.debug(u"deviceStopComm() method called.")
        indigo.server.log(u"Stopping Spa device: " + dev.name)

    def connectSpa(self):
        if self.myspa.is_alive():
            return
        self.logger.info("Attempting to setup Library and connect to any compatible Spas...")
        self.logger.debug(f"Number of Active Threads: {threading.active_count()}")
        self.myspa.start()

    def menuLogSpaDetails(self):
        self.myspa.log_details()

    ############################################################################
    # Mapping Indigo child devices <-> geckolib objects

    @staticmethod
    def _facade_item(facade, device_type, props):
        """Find the geckolib object behind a child Indigo device.

        Devices are matched on their stored geckolib key (the ui_key prop: "P1",
        "BL", "LI"...), which is stable across library versions.  The list index
        (device_number) is only used for old devices that have no key stored,
        because the order of the facade lists is not stable.
        """
        if device_type == "geckoSpaEco":
            return facade.eco_mode
        items = {
            "geckoSpaPump": facade.pumps,
            "geckoSpaBlower": facade.blowers,
            "geckoSpaLight": facade.lights,
        }.get(device_type, [])
        key = str(props.get("ui_key", ""))
        if key:
            for item in items:
                if str(item.key) == key:
                    return item
            return None
        try:
            index = int(props.get("device_number", -1))
        except (TypeError, ValueError):
            return None
        return items[index] if 0 <= index < len(items) else None

    @staticmethod
    def _switch_coroutine(item, turn_on):
        """Coroutine that turns a pump, blower, light or eco mode on or off."""
        method = getattr(item, "async_turn_on" if turn_on else "async_turn_off", None)
        if method is not None:
            return method()
        # Fallback for objects without turn on/off (geckolib 0.4.x pumps): last mode is the
        # highest speed, first is OFF.
        return item.async_set_mode(item.modes[-1] if turn_on else item.modes[0])

    def _connected_facade(self, description):
        """The current facade, or None (logged) if we can't send commands right now."""
        facade = self.myspa.facade if self.myspa is not None else None
        if facade is None or not self.myspa.is_connected:
            self.logger.warning(f"Not connected to spa.  Cannot send {description}.")
            return None
        return facade

    def process_update(self, update):
        if update['type'] != 'onoff_changed':
            return
        device_type = update['deviceTypeId']
        key = str(update['key'])
        new_value = update['new_value']
        for device in indigo.devices.iter(filter="self"):
            if device.deviceTypeId != device_type:
                continue
            # Eco mode has a single device; everything else matches on the geckolib key.
            if device_type != "geckoSpaEco" and str(device.ownerProps.get("ui_key", "")) != key:
                continue
            if device.states.get("onOffState") != new_value:
                device.updateStateOnServer('onOffState', new_value)
                self.logger.info(f"Updated {device.name} status to {new_value}")
            mode = update.get('mode')
            if mode is not None and "mode" in device.states and device.states.get("mode") != mode:
                device.updateStateOnServer('mode', mode)
                self.logger.info(f"Updated {device.name} mode to {mode}")
        in_use = update.get('spa_in_use')
        if in_use is not None:
            for device in indigo.devices.iter(filter="self"):
                if device.deviceTypeId == "geckoSpaDevice" and device.states.get("spa_in_use") != in_use:
                    device.updateStateOnServer('spa_in_use', in_use)
                    self.logger.info(f"Updated {device.name} spa in use to {in_use}")

    def enqueue_update(self, update):
        self.update_queue.put(update)

    def runConcurrentThread(self):
        try:
            x = 0
            last_day = datetime.datetime.now().day
            self.sleep(10)
            self.refreshData()
            while not self.stopThread:
                # Wait for up to 5 seconds for an update from the spa observers
                try:
                    update = self.update_queue.get(timeout=5)
                    self.process_update(update)
                except queue.Empty:
                    pass

                x += 1
                if x > 12:
                    self.refreshData()
                    x = 0
                    day = datetime.datetime.now().day
                    if day != last_day:  # Next day
                        last_day = day
                        self.updateTimers()

        except self.StopThread:
            pass
        except Exception:
            self.logger.exception("Exception in runConcurrentThread")

    def shutdown(self):
        self.logger.debug(u"shutdown() method called.")
        if self.myspa is not None:
            self.myspa.stop()

    def startup(self):
        self.logger.debug(u"Starting Gecko Spa Plugin. startup() method called.")

    def actionControlDevice(self, action, dev):
        if dev.deviceTypeId not in ONOFF_DEVICE_TYPES:
            return
        if action.deviceAction == indigo.kDeviceAction.TurnOn:
            turn_on = True
        elif action.deviceAction == indigo.kDeviceAction.TurnOff:
            turn_on = False
        elif action.deviceAction == indigo.kDeviceAction.Toggle:
            turn_on = None
        else:
            return

        facade = self._connected_facade(f'"{dev.name}" command')
        if facade is None:
            return
        device_type = dev.deviceTypeId
        props = dict(dev.ownerProps)
        item = self._facade_item(facade, device_type, props)
        if item is None:
            self.logger.error(
                f'"{dev.name}" (key {props.get("ui_key")}) does not match any '
                f'{ONOFF_DEVICE_TYPES[device_type]} on the spa.  Delete and re-create the spa devices.'
            )
            return
        if turn_on is None:
            turn_on = not item.is_on

        def factory(current_facade):
            target = self._facade_item(current_facade, device_type, props)
            if target is None:
                raise LookupError(f"{ONOFF_DEVICE_TYPES[device_type]} {props.get('ui_key')} not found on spa")
            return self._switch_coroutine(target, turn_on)

        self.myspa.run_command(f'"{dev.name}" {"on" if turn_on else "off"}', factory)


    def actionControlUniversal(self, action, dev):
        ###### BEEP ######
        if action.deviceAction == indigo.kUniversalAction.Beep:
            # Beep the hardware module (dev) here:
            # ** IMPLEMENT ME **
            self.logger.info(f"sent \"{dev.name}\" beep request")

        ###### ENERGY UPDATE ######
        elif action.deviceAction == indigo.kUniversalAction.EnergyUpdate:
            # Request hardware module (dev) for its most recent meter data here:
            # ** IMPLEMENT ME **
            self.logger.info(f"sent \"{dev.name}\" energy update request")

        ###### ENERGY RESET ######
        elif action.deviceAction == indigo.kUniversalAction.EnergyReset:
            # Request that the hardware module (dev) reset its accumulative energy usage data here:
            # ** IMPLEMENT ME **
            self.logger.info(f"sent \"{dev.name}\" energy reset request")

        ###### STATUS REQUEST ######
        elif action.deviceAction == indigo.kUniversalAction.RequestStatus:
            # Query hardware module (dev) for its current status here:
            # ** IMPLEMENT ME **
            self.logger.info(f"sent \"{dev.name}\" status request")


    def refreshOnOffState(self):
        facade = self.myspa.facade if self.myspa is not None else None
        if facade is None:
            return
        try:
            for device in indigo.devices.iter(filter="self"):
                if device.deviceTypeId not in ONOFF_DEVICE_TYPES:
                    continue
                item = self._facade_item(facade, device.deviceTypeId, device.ownerProps)
                if item is None:
                    self.logger.debug(f"{device.name}: no matching {ONOFF_DEVICE_TYPES[device.deviceTypeId]} on spa")
                    continue
                is_on = bool(item.is_on)
                if device.states.get("onOffState") != is_on:
                    device.updateStateOnServer("onOffState", is_on)
                if device.deviceTypeId == "geckoSpaPump" and "mode" in device.states:
                    mode = str(item.mode)
                    if device.states.get("mode") != mode:
                        device.updateStateOnServer("mode", mode)
        except Exception:
            self.logger.exception(u"Error refreshing devices. Please check settings.")

    @staticmethod
    def _sensor_states(facade):
        """Main device states from the spa's sensors and binary sensors, keyed by accessor tag."""
        states = []
        for sensor in [*facade.sensors, *facade.binary_sensors]:
            accessor = getattr(sensor, "accessor", None)
            state_id = SENSOR_STATES.get(getattr(accessor, "tag", None))
            if state_id is None:
                continue
            if hasattr(sensor, "is_on") and state_id != "smart_winter_risk":
                states.append({'key': state_id, 'value': bool(sensor.is_on)})
            else:
                states.append({'key': state_id, 'value': str(sensor.state)})
        return states

    def _mark_spa_offline(self):
        status = str(self.myspa.status_sensor) if self.myspa.status_sensor is not None else "Not connected"
        for device in indigo.devices.iter(filter="self.geckoSpaDevice"):
            if device.states.get("deviceIsOnline", True) or device.states.get("deviceStatus") != status:
                device.updateStatesOnServer([
                    {'key': 'deviceIsOnline', 'value': False},
                    {'key': 'deviceStatus', 'value': status},
                ])

    def refreshData(self):
        """
        The refreshData() method controls the updating of all plugin
        devices.
        """
        self.logger.debug(u"refreshData() method called.")

        if self.myspa is None or self.myspa.facade is None:
            self._mark_spa_offline()
            return True

        try:
            # Check to see if there have been any devices created.
            for device in indigo.devices.iter(filter="self"):
                if self.myspa !=None:
                    if self.myspa.facade !=None:
                        if device.deviceTypeId == "geckoSpaDevice":
                            self.logger.debug(u"Updating data...")
                            if self.myspa != None:
                                pingstring = str(self.myspa.ping_sensor)
                                spaname = self.myspa.spa_name
                                spastate = str(self.myspa.spa_state)
                                radiosensor = str(self.myspa.radio_sensor)
                                statusstring = str(self.myspa.status_sensor)
                                if self.myspa.facade != None:
                                    #pumps = self.myspa.facade.pumps
                                    #blowers = self.myspa.facade.blowers
                                    #lights = self.myspa.facade.lights
                                    #reminders = self.myspa.facade.reminders_manager.reminders
                                    water_care = str(self.myspa.facade.water_care)  #WaterCare: Standard
                                    waterheaterstring = str(self.myspa.facade.water_heater)  #Heater: Temperature 39.5°C, SetPoint 39.5°C, Real SetPoint 39.5°C, Operation Idle
                                    targettemperature = float(self.myspa.facade.water_heater.target_temperature)
                                    max_temp = float(self.myspa.facade.water_heater.max_temp)
                                    currenttemp = float(self.myspa.facade.water_heater.current_temperature)
                                    heater_currentoperation = str(self.myspa.facade.water_heater.current_operation)
                                        # print(self.myspa.facade.pumps[0].is_on)
                                        # print(self.myspa.facade.pumps[3].modes)
                                        # print(self.myspa.facade.pumps[2].mode)
                                    # lines.append(f"SpaPackStruct.xml revision {self.facade.spa.revision} \n" +
                                    #              f"intouch version EN {self.facade.spa.intouch_version_en}\n" +
                                    #              f"intouch version CO {self.facade.spa.intouch_version_co}\n" +
                                    #              f"Spa pack {self.facade.spa.pack} {self.facade.spa.version}\n" +
                                    #              f"Low level configuration # {self.facade.spa.config_number}\n" +
                                    #              f"Config version {self.facade.spa.config_version}\n" +
                                    #              f"Log version {self.facade.spa.log_version}\n" +
                                    #              f"Pack type {self.facade.spa.pack_type}\n")
                                    intouchversion = str(f"intouch version EN {self.myspa.facade.spa.intouch_version_en}")
                                    intouch_spapack = str(f"Spa pack {self.myspa.facade.spa.pack} {self.myspa.facade.spa.version}")
                                    spapacktype = str(f"Pack type {self.myspa.facade.spa.pack_type}")
                                    spa_config  =str( f"Config version {self.myspa.facade.spa.config_version}")
                                    spa_logversion = str( f"Log version {self.myspa.facade.spa.log_version}")
                                    economy_mode = str(self.myspa.facade.eco_mode.is_on)
                                    numpumps = len(self.myspa.facade.pumps)
                                    numblowers = len(self.myspa.facade.blowers)
                                    numlights = len(self.myspa.facade.lights)
                                    # True while any pump, blower or light is running (geckolib >= 1.0.1).
                                    in_use_sensor = getattr(self.myspa.facade, "spa_in_use_sensor", None)
                                    spaisinuse = bool(in_use_sensor.is_on) if in_use_sensor is not None else False
                                    now = datetime.datetime.now()

                                    # Format the datetime using %c
                                    formatted_date = now.strftime("%c")
                                    updatedStates = [
                                        {'key': 'deviceIsOnline', 'value': True},
                                        {'key': 'deviceStatus', 'value': statusstring},
                                        {'key': 'deviceLastUpdated', 'value': formatted_date},
                                        {'key': 'spa_in_use', 'value': spaisinuse},
                                        {'key': 'waterheater_target_temperature', 'value': targettemperature},
                                        {'key': 'ping_sensor', 'value': pingstring},
                                        {'key': 'spa_name', 'value': spaname},
                                        {'key': 'radio_sensor', 'value': radiosensor},
                                        {'key': 'Status', 'value': statusstring},
                                        {'key': 'watercare_mode', 'value': water_care},
                                        {'key': 'spa_state', 'value': spastate},
                                        {'key': 'waterheater', 'value': waterheaterstring},
                                        {'key': 'economy_mode', 'value': economy_mode},
                                        {'key': 'waterheater_current_operation', 'value': heater_currentoperation},
                                        {'key': 'num_pumps', 'value': int(numpumps)},
                                        {'key': 'num_blowers', 'value': int(numblowers)},
                                        {'key': 'num_lights', 'value': int(numlights)},
                                        {'key': 'intouch_version', 'value': intouchversion},
                                        {'key': 'intouch_spa_pack', 'value': intouch_spapack},
                                        {'key': 'intouch_spa_config', 'value': spa_config},
                                        {'key': 'intouch_spa_logversion', 'value': spa_logversion},
                                        {'key': 'intouch_spa_pack_type', 'value': spapacktype},
                                    ]
                                    device.updateStatesOnServer(updatedStates)

                                    try:
                                        x = 1
                                        newstates = []
                                        for pump in self.myspa.facade.pumps:
                                            key = "pump_"+str(x)+"_is_on"
                                            if pump.is_on:
                                                value = True
                                            else:
                                                value = False
                                            newstates.append({'key':key, 'value':value})
                                            x = x + 1
                                        x = 1
                                        for blower in self.myspa.facade.blowers:
                                            key = "blower_"+str(x)+"_is_on"
                                            if blower.is_on:
                                                value = True
                                            else:
                                                value = False
                                            newstates.append({'key':key, 'value':value})
                                            x =x +1
                                        x = 1
                                        for light in self.myspa.facade.lights:
                                            key = "light_"+str(x)+"_is_on"
                                            if light.is_on:
                                                value = True
                                            else:
                                                value = False
                                            newstates.append({'key':key, 'value':value})
                                            x = x + 1
                                        x = 1
                                        for reminder in self.myspa.facade.reminders_manager.reminders:
                                            key = "reminder"+str(x)
                                            value = str(reminder)
                                            newstates.append({'key':key, 'value':value})
                                            x = x +1
                                            if x > 6:  # only 6 reminder fields in devices.
                                                break
                                        for reminder in self.myspa.facade.reminders_manager.reminders:
                                            state_id = REMINDER_STATES.get(getattr(reminder.reminder_type, "name", ""))
                                            if state_id is not None:
                                                newstates.append({'key': state_id, 'value': int(reminder.days)})
                                        newstates.extend(self._sensor_states(self.myspa.facade))
                                        # Only write states this device defines (e.g. a spa with more pumps
                                        # than pump_N_is_on states would otherwise fail the whole update).
                                        newstates = [state for state in newstates if state['key'] in device.states]
                                        device.updateStatesOnServer(newstates)
                                    except:
                                        self.logger.debug("Exception with status of pumps/blowers/lights",exc_info=True)

                                try:
                                    # Initialize newstates_again
                                    newstates_again = []

                                    # Key for storing heater state
                                    key = "Master_Heater"

                                    # Get current heater state as boolean
                                    heater_now_on = heater_currentoperation == "Heating"

                                    # Add current heater state to newstates_again
                                    newstates_again.append({'key': key, 'value': heater_now_on})

                                    # Retrieve the previous heater state, defaulting to False if not set
                                    prev_heater_state = device.states.get("Master_Heater", False)

                                    # Ensure self.current_heater is initialized
                                    if not hasattr(self, 'current_heater'):
                                        self.current_heater = float(device.states.get('master_heater_timeON_timer', 0))

                                    # Initialize self.heater_timer if it doesn't exist
                                    if not hasattr(self, 'heater_timer'):
                                        self.heater_timer = None

                                    # Heater just turned on
                                    if not prev_heater_state and heater_now_on:
                                        self.heater_timer = t.time()
                                        _LOGGER.debug("Heater just turned ON, timer started.")

                                    # Heater is on
                                    elif heater_now_on:
                                        if self.heater_timer is None:
                                            # Heater was on when the program started; start timer
                                            self.heater_timer = t.time()
                                            _LOGGER.debug("Heater is ON, but timer was None; timer started.")

                                        current_session_time = t.time() - self.heater_timer
                                        total_time = self.current_heater + current_session_time

                                        # Update the readable total time
                                        key = "master_heater_timeON"
                                        timedelta_obj = datetime.timedelta(seconds=total_time)
                                        string_timedelta = human_readable.precise_delta(timedelta_obj, minimum_unit="minutes")
                                        value = str(string_timedelta)
                                        newstates_again.append({'key': key, 'value': value})
                                        _LOGGER.debug(f"Heater is ON, total time updated: {value}")

                                    # Heater just turned off
                                    elif prev_heater_state and not heater_now_on:
                                        if self.heater_timer is not None:
                                            session_time = t.time() - self.heater_timer
                                            self.current_heater += session_time

                                            # Update the cumulative timer
                                            key = "master_heater_timeON_timer"
                                            value = self.current_heater
                                            newstates_again.append({'key': key, 'value': value})

                                            # Update the all-time total
                                            key = "master_heater_timeON_timer_alltime"
                                            total_all_time = float(device.states.get('master_heater_timeON_timer_alltime', 0))
                                            total_all_time += session_time
                                            newstates_again.append({'key': key, 'value': total_all_time})

                                            # Reset the timer
                                            self.heater_timer = None
                                            _LOGGER.debug("Heater just turned OFF, session time added.")

                                        # Update the readable total time after turning off
                                        key = "master_heater_timeON"
                                        total_time = self.current_heater
                                        timedelta_obj = datetime.timedelta(seconds=total_time)
                                        string_timedelta = human_readable.precise_delta(timedelta_obj, minimum_unit="minutes")
                                        value = str(string_timedelta)
                                        newstates_again.append({'key': key, 'value': value})
                                        _LOGGER.debug(f"Heater just turned OFF, total time: {value}")

                                    # Heater remains off
                                    elif not heater_now_on:
                                        # Ensure timer is reset
                                        if self.heater_timer is not None:
                                            self.heater_timer = None
                                            _LOGGER.debug("Heater remains OFF, timer reset.")

                                        # No need to update timers or readable total time
                                        _LOGGER.debug("Heater remains OFF, no action needed.")

                                except Exception:
                                    self.logger.debug("Exception", exc_info=True)

                                if self.myspa.get_shared_data() != None:
                                    current_status = self.myspa.get_shared_data()
                                    self.logger.debug(f"Raw States = shared data:{current_status}")
                                    if "RhWaterTemp" in current_status:
                                        key = "current_temp"
                                        value = "{:.2f}".format(float(current_status['RhWaterTemp']))
                                        newstates_again.append({'key':key, 'value':value})
                                    else:  ## use sensitive above, until available use current temp from water heater
                                        key = "current_temp"
                                        value = "{:.2f}".format(float(currenttemp))
                                        newstates_again.append({'key': key, 'value': value})

                                    newstates_again.append({"key":"raw_states", "value":str(current_status)})
                                    device.updateStatesOnServer(newstates_again)


            self.refreshOnOffState()
            return True

        except Exception as error:
            self.logger.exception(u"Error refreshing devices. Please check settings.")
            return False

    def updateTimers(self):
        self.logger.debug("24 hours gone by updating states")
        for device in indigo.devices.iter(filter="self"):
            if device.deviceTypeId == "geckoSpaDevice":
                Devicecurrent_heater = float(device.states['master_heater_timeON_timer'])
                self.heater_timer = t.time()  ## reset current timer in case running.
                self.current_heater = 0  # Reset the cumulative heater time after 24 hours
                append_states = []
                key = "master_heater_timeON_timer"
                value = 0
                append_states.append({'key': key, 'value': value})
                todaydeltastring = device.states['master_heater_timeON']
                key = "master_heater_timeON_yesterday"
                value = str(todaydeltastring)
                append_states.append({'key': key, 'value': value})
                key = "master_heater_timeON"
                timedelta = datetime.timedelta(seconds=0)
                stringtimedelta = human_readable.precise_delta(timedelta, minimum_unit="minutes")
                value = str(stringtimedelta)
                append_states.append({'key': key, 'value': value})
                device.updateStatesOnServer(append_states)
## ACtions

    ############################################################################
    # Action menu lists (empty if the spa isn't connected yet)

    def _menu_facade(self):
        return self.myspa.facade if self.myspa is not None else None

    def actionReturnPumps(self, filter, valuesDict, typeId, targetId):
        facade = self._menu_facade()
        if facade is None:
            return []
        return [(index, f"Pump : {index + 1}") for index, _pump in enumerate(facade.pumps)]

    def actionReturnWatercare(self, filter, valuesDict, typeId, targetId):
        facade = self._menu_facade()
        if facade is None:
            return []
        return [(mode, f"WaterCare Mode : {mode}") for mode in facade.water_care.modes]

    def actionReturnPumpStates(self, filter, valuesDict, typeId, targetId):
        facade = self._menu_facade()
        if facade is None:
            return []
        menu = []
        for index, pump in enumerate(facade.pumps):
            for mode in pump.modes:
                menu.append((mode, f"Pump {index + 1} State : {mode}"))
        self.logger.debug(f"Pump States:\n{menu}")
        return menu

    def actionReturnBlowers(self, filter, valuesDict, typeId, targetId):
        facade = self._menu_facade()
        if facade is None:
            return []
        return [(index, f"Blower : {index + 1}") for index, _blower in enumerate(facade.blowers)]

    def actionReturnLights(self, filter, valuesDict, typeId, targetId):
        facade = self._menu_facade()
        if facade is None:
            return []
        return [(index, f"Light : {index + 1}") for index, _light in enumerate(facade.lights)]

    def actionReturnTemp(self, filter, valuesDict, typeId, targetId):
        facade = self._menu_facade()
        if facade is None:
            return []
        menu = []
        temp = float(facade.water_heater.min_temp)
        max_temp = float(facade.water_heater.max_temp)
        while temp <= max_temp:
            menu.append((temp, f"Temp : {temp}"))
            temp += 0.5
        return menu

    ############################################################################
    # Actions

    def _indexed_switch_action(self, pluginAction, prop, list_name, label, turn_on):
        """Turn the blower/light selected in an action on or off."""
        description = f"{label} {'on' if turn_on else 'off'}"
        facade = self._connected_facade(description)
        if facade is None:
            return
        try:
            index = int(pluginAction.props.get(prop))
        except (TypeError, ValueError):
            self.logger.error(f"{description}: no {label.lower()} selected in action.")
            return
        if not 0 <= index < len(getattr(facade, list_name)):
            self.logger.error(f"{description}: {label} {index + 1} does not exist on this spa.")
            return
        self.myspa.run_command(
            f"{label} {index + 1} {'on' if turn_on else 'off'}",
            lambda current: self._switch_coroutine(getattr(current, list_name)[index], turn_on),
        )

    def sendPumpAction(self, pluginAction, device):
        self.logger.debug("pluginAction " + str(pluginAction))
        facade = self._connected_facade("pump mode")
        if facade is None:
            return
        try:
            index = int(pluginAction.props.get("actionPump"))
        except (TypeError, ValueError):
            self.logger.error("Pump mode: no pump selected in action.")
            return
        mode = str(pluginAction.props.get("statePump"))
        if not 0 <= index < len(facade.pumps):
            self.logger.error(f"Pump mode: Pump {index + 1} does not exist on this spa.")
            return
        modes = facade.pumps[index].modes
        # geckolib 1.x uses the user-demand names (HI/LO); actions saved under 0.4.x may say HIGH/LOW.
        mode = LEGACY_PUMP_MODES.get(mode, mode) if mode not in modes else mode
        if mode not in modes:
            self.logger.info(f"Selected Mode {mode}, not available for this pump.  Only these modes are available: {modes}")
            return
        self.logger.info("Selected Mode pump validated by spa.  Setting Now.")
        self.myspa.run_command(
            f"Pump {index + 1} mode {mode}",
            lambda current: current.pumps[index].async_set_mode(mode),
        )

    def sendWatercareAction(self, pluginAction, device):
        self.logger.debug("pluginAction " + str(pluginAction))
        facade = self._connected_facade("water care mode")
        if facade is None:
            return
        mode = pluginAction.props.get("actionWater")
        if mode not in facade.water_care.modes:
            self.logger.info(f"Selected Mode {mode}, not available for this Spa.  Only these modes are available: {facade.water_care.modes}")
            return
        self.logger.info("Selected Mode Watercare validated by spa.  Setting Now.")
        self.myspa.run_command(
            f"water care mode {mode}",
            lambda current: current.water_care.async_set_mode(mode),
        )

    def sendBlowerOn(self, pluginAction, device):
        self._indexed_switch_action(pluginAction, "actionBlower", "blowers", "Blower", True)

    def sendBlowerOff(self, pluginAction, device):
        self._indexed_switch_action(pluginAction, "actionBlower", "blowers", "Blower", False)

    def sendLightOn(self, pluginAction, device):
        self._indexed_switch_action(pluginAction, "actionLight", "lights", "Light", True)

    def sendLightOff(self, pluginAction, device):
        self._indexed_switch_action(pluginAction, "actionLight", "lights", "Light", False)

    def _eco_action(self, turn_on):
        description = f"eco mode {'on' if turn_on else 'off'}"
        facade = self._connected_facade(description)
        if facade is None:
            return
        if facade.eco_mode is None:
            self.logger.error("This spa does not have an eco mode.")
            return
        self.myspa.run_command(description, lambda current: self._switch_coroutine(current.eco_mode, turn_on))

    def sendEcoOn(self, pluginAction, device):
        self._eco_action(True)

    def sendEcoOff(self, pluginAction, device):
        self._eco_action(False)

    def _set_target_temperature(self, description, new_target):
        """new_target(water_heater) -> temperature; evaluated on the spa loop."""
        if self._connected_facade(description) is None:
            return

        def factory(current):
            heater = current.water_heater
            target = min(max(float(new_target(heater)), float(heater.min_temp)), float(heater.max_temp))
            return heater.async_set_target_temperature(target)

        self.myspa.run_command(description, factory)

    def increaseTemp(self, pluginAction, device):
        self._set_target_temperature("increase temperature", lambda heater: heater.target_temperature + 0.5)

    def decreaseTemp(self, pluginAction, device):
        self._set_target_temperature("decrease temperature", lambda heater: heater.target_temperature - 0.5)

    def setTemp(self, pluginAction, device):
        try:
            temp = float(pluginAction.props.get("actionTemp"))
        except (TypeError, ValueError):
            self.logger.error("Set temperature: no temperature selected in action.")
            return
        self._set_target_temperature(f"set temperature {temp}", lambda heater: temp)

    def actionReturnReminders(self, filter, valuesDict, typeId, targetId):
        facade = self._menu_facade()
        if facade is None:
            return []
        return [
            (str(int(reminder.reminder_type)), str(reminder))
            for reminder in facade.reminders_manager.reminders
        ]

    def resetReminder(self, pluginAction, device):
        facade = self._connected_facade("reset reminder")
        if facade is None:
            return
        try:
            reminder_type = int(pluginAction.props.get("reminderType"))
            days = int(str(pluginAction.props.get("reminderDays", "")).strip())
        except (TypeError, ValueError):
            self.logger.error("Reset Reminder: choose a reminder and enter a whole number of days.")
            return
        if not 1 <= days <= 999:
            self.logger.error(f"Reset Reminder: days must be between 1 and 999 (got {days}).")
            return
        reminder = next((r for r in facade.reminders_manager.reminders if int(r.reminder_type) == reminder_type), None)
        if reminder is None:
            self.logger.error(f"Reset Reminder: reminder type {reminder_type} is not on this spa.")
            return
        self.myspa.run_command(
            f"{reminder.description} reminder reset to {days} days",
            lambda current: current.reminders_manager.set_reminder(reminder.reminder_type, days),
        )

    def resetTimer(self, pluginAction, device):
        self.logger.debug("reset Heater Timer " + str(pluginAction))
        # Reset the running totals too, otherwise the next refresh writes the old total back.
        self.current_heater = 0
        if self.heater_timer is not None:
            self.heater_timer = t.time()
        device.updateStatesOnServer([
            {'key': 'master_heater_timeON', 'value': ""},
            {'key': 'master_heater_timeON_timer', 'value': 0},
        ])


    def toggleDebugEnabled(self):
        """
        Toggle debug on/off.
        """
        self.logger.debug(u"toggleDebugEnabled() method called .")

        if int(self.logLevel) < 20:
            #self.debug = True
            self.logLevel = logging.INFO
            self.indigo_log_handler.setLevel(self.logLevel)
            #self.plugin_file_handler.setLevel(self.fileloglevel)
            self._LOGGER.setLevel(self.logLevel)
            indigo.server.log(u"Debugging toggled to Info")

        else:
            self.logLevel = logging.DEBUG
            self.indigo_log_handler.setLevel(self.logLevel)
            #self.plugin_file_handler.setLevel(self.logLevel)
            self._LOGGER.setLevel(self.logLevel)
            indigo.server.log(u"Debugging toggled to Debug.")

