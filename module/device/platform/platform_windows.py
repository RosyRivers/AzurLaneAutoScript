import ctypes
import os
import re
import subprocess
import time
import typing as t

from deploy.Windows.utils import DataProcessInfo
from module.base.decorator import del_cached_property, run_once
from module.base.timer import Timer
from module.device.connection import AdbDeviceWithStatus
from module.device.platform.platform_base import PlatformBase, serial_to_id
from module.device.platform.emulator_windows import Emulator, EmulatorInstance, EmulatorManager
from module.logger import logger


class EmulatorUnknown(Exception):
    pass


def get_focused_window():
    return ctypes.windll.user32.GetForegroundWindow()


def set_focus_window(hwnd):
    ctypes.windll.user32.SetForegroundWindow(hwnd)


def minimize_window(hwnd):
    ctypes.windll.user32.ShowWindow(hwnd, 6)


def get_window_title(hwnd):
    """Returns the window title as a string."""
    text_len_in_characters = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
    string_buffer = ctypes.create_unicode_buffer(
        text_len_in_characters + 1)  # +1 for the \0 at the end of the null-terminated string.
    ctypes.windll.user32.GetWindowTextW(hwnd, string_buffer, text_len_in_characters + 1)
    return string_buffer.value


def flash_window(hwnd, flash=True):
    ctypes.windll.user32.FlashWindow(hwnd, flash)


class PlatformWindows(PlatformBase, EmulatorManager):
    # Results of `MuMuManager.exe info -v all` are reused within this period,
    # so that consecutive detections (e.g. Connection.__init__ then adb_connect on 10061)
    # don't spawn MuMuManager twice, or wait twice for its timeout when it hangs.
    _mumu12_info_ttl = 1.5

    def _iter_mumu12_emulators(self) -> t.List[Emulator]:
        """
        Return candidate MuMuPlayer12 installations, preferring configured EmulatorInfo.path
        to avoid unnecessary registry/process scans on startup.
        """
        info = self.emulator_info
        if info.path and Emulator.path_to_type(info.path) == Emulator.MuMuPlayer12 and os.path.exists(info.path):
            return [Emulator(info.path)]
        return [emu for emu in self.all_emulators if emu == Emulator.MuMuPlayer12]

    def _mumu12_info_cache(self) -> dict:
        cache = self.__dict__.get('_mumu12_info_cache_data')
        if cache is None:
            cache = {}
            self.__dict__['_mumu12_info_cache_data'] = cache
        return cache

    def mumu12_info_cache_clear(self):
        """
        Drop cached MuMuManager results, call this when the emulator is (re)started.
        """
        self._mumu12_info_cache().clear()

    def _get_mumu12_info(self, emu: Emulator) -> t.Dict[int, dict]:
        """
        Query MuMuManager.exe with a short-lived cache.
        Failures ({}) are cached as well, to avoid waiting for a hanging MuMuManager repeatedly.
        """
        cache = self._mumu12_info_cache()
        key = str(emu.path).lower()
        now = time.monotonic()
        cached = cache.get(key)
        if cached is not None and now - cached[0] < self._mumu12_info_ttl:
            return cached[1]
        info = emu.get_mumu12_instances_info()
        cache[key] = (time.monotonic(), info)
        return info

    def _apply_detected_serial(self, new_serial: str, source: str, write_config: bool = True) -> str:
        """
        Apply a detected MuMu12 serial: update self.serial, write back config if needed,
        and invalidate emulator instance cache when serial changed.

        Args:
            new_serial: Detected serial, such as 127.0.0.1:16448
            source: Description used in logs
            write_config: True to write back Alas.Emulator.Serial

        Returns:
            str: new_serial
        """
        old_serial = self.serial
        if new_serial != old_serial:
            logger.info(f'MuMu12 port detected ({source}): {old_serial} -> {new_serial}')
        # _update_serial also syncs config when self.serial is already correct but config is not
        if self._update_serial(new_serial, write_config=write_config):
            del_cached_property(self, 'all_emulator_instances')
        return new_serial

    def detect_mumu12_serial(self, write_config: bool = True, allow_auto_single: bool = False) -> t.Optional[str]:
        """
        Detect live ADB serial of the configured MuMuPlayer12 instance via MuMuManager.exe
        (falling back to VM config files if MuMuManager.exe is unavailable), and update
        self.serial / config when the port has changed.

        Returns:
            str or None: Resolved MuMu12 serial if detected, otherwise None
        """
        if self.is_over_http or self.is_wsa or self.is_bluestacks_hyperv \
                or self.is_local_network_device or self.is_chinac_phone_cloud:
            return None

        info = self.emulator_info
        is_mumu_info = (
            info.emulator == Emulator.MuMuPlayer12
            or (bool(info.path) and Emulator.path_to_type(info.path) == Emulator.MuMuPlayer12)
        )
        is_mumu_serial = self.is_mumu12_family
        is_auto_serial = (str(self.config.Emulator_Serial) == 'auto')

        if not (is_mumu_info or is_mumu_serial or (allow_auto_single and is_auto_serial)):
            return None
        # Do not override non-MuMu serials (e.g. LDPlayer/Nox/USB phone) even if EmulatorInfo still says MuMuPlayer12
        if not is_auto_serial and not self.serial.startswith('127.0.0.1:'):
            return None
        if not is_auto_serial and (
                self.is_ldplayer_bluestacks_family or self.is_nox_family or self.is_vmos):
            return None

        mumu_emus = self._iter_mumu12_emulators()
        if not mumu_emus:
            return None

        target_id = EmulatorInstance.mumu12_name_to_id(info.name)
        if target_id is None and not is_auto_serial:
            target_id = serial_to_id(self.serial)

        if target_id is not None:
            return self._detect_mumu12_target(mumu_emus, target_id, write_config=write_config)

        # target_id is unknown (e.g. Serial="auto" or MuMu12 with non-standard port and empty EmulatorInfo.name)
        if not (is_mumu_info or allow_auto_single):
            return None
        # When EmulatorInfo isn't explicitly MuMuPlayer12, refuse to guess if another emulator type is running
        if not is_mumu_info:
            for exe in self.iter_running_emulator():
                if Emulator.path_to_type(exe) != Emulator.MuMuPlayer12:
                    return None

        running_serials = []
        for emu in mumu_emus:
            for entry in self._get_mumu12_info(emu).values():
                if entry.get('serial') and (entry.get('is_android_started') or entry.get('is_process_started')):
                    running_serials.append(entry['serial'])

        if len(running_serials) == 1:
            return self._apply_detected_serial(
                running_serials[0], source='single running instance', write_config=write_config)
        return None

    def _detect_mumu12_target(self, mumu_emus: t.List[Emulator], target_id: int,
                              write_config: bool = True) -> t.Optional[str]:
        """
        Detect serial of a known MuMu12 instance id.
        """
        live_matches = []
        stopped_found = False
        any_manager_data = False
        for emu in mumu_emus:
            mumu_info = self._get_mumu12_info(emu)
            if mumu_info:
                any_manager_data = True
            entry = mumu_info.get(target_id)
            if entry is None:
                continue
            if entry.get('serial'):
                live_matches.append(entry['serial'])
            else:
                stopped_found = True

        if len(live_matches) == 1:
            return self._apply_detected_serial(
                live_matches[0], source=f'MuMuManager, instance {target_id}', write_config=write_config)
        # MuMuManager answered but the instance is stopped or ambiguous, don't guess from config files
        if live_matches or stopped_found or any_manager_data:
            return None

        # Fallback to VM config files (.nemu / vm_config.json) when MuMuManager.exe failed
        cfg_matches = []
        for emu in mumu_emus:
            for inst in emu._iter_mumu12_instances(mumu_info={}):
                if inst.MuMuPlayer12_id == target_id and inst.serial:
                    cfg_matches.append(inst.serial)
        if len(cfg_matches) == 1:
            return self._apply_detected_serial(
                cfg_matches[0], source=f'VM config, instance {target_id}', write_config=write_config)
        return None

    @classmethod
    def execute(cls, command):
        """
        Args:
            command (str):

        Returns:
            subprocess.Popen:
        """
        command = command.replace(r"\\", "/").replace("\\", "/").replace('"', '"')
        logger.info(f'Execute: {command}')
        # `close_fds` only work on Windows
        # `start_new_session` to avoid emulator getting tree-killed when Alas gets killed
        return subprocess.Popen(command, close_fds=True, start_new_session=True)

    @classmethod
    def kill_process_by_regex(cls, regex: str) -> int:
        """
        Kill processes with cmdline match the given regex.

        Args:
            regex:

        Returns:
            int: Number of processes killed
        """
        # Import psutil on demand, it costs about 11ms and is only used here,
        # keeping it out of the startup path of the device stack
        import psutil

        count = 0

        for proc in psutil.process_iter():
            cmdline = DataProcessInfo(proc=proc, pid=proc.pid).cmdline
            if re.search(regex, cmdline):
                logger.info(f'Kill emulator: {cmdline}')
                proc.kill()
                count += 1

        return count

    def _emulator_start(self, instance: EmulatorInstance):
        """
        Start a emulator without error handling
        """
        exe: str = instance.emulator.path
        if instance == Emulator.MuMuPlayer:
            # NemuPlayer.exe
            self.execute(exe)
        elif instance == Emulator.MuMuPlayerX:
            # NemuPlayer.exe -m nemu-12.0-x64-default
            self.execute(f'"{exe}" -m {instance.name}')
        elif instance == Emulator.MuMuPlayer12:
            # MuMuManager.exe api -v 0 launch_player
            # Launch via MuMuManager instead of MuMuPlayer.exe/MuMuNxMain.exe.
            # MuMuNxMain.exe is a GUI singleton, if two instances get launched at the same time,
            # the second launch request is handed over to a MuMuNxMain.exe that is still initializing
            # and gets silently dropped, while MuMuManager queues requests in backend service.
            if instance.MuMuPlayer12_id is None:
                logger.warning(f'Cannot get MuMu instance index from name {instance.name}')
            self.execute(f'"{Emulator.single_to_console(exe)}" api -v {instance.MuMuPlayer12_id} launch_player')
        elif instance == Emulator.LDPlayer14 or instance == Emulator.LDPlayer9:
            # ldconsole.exe launch --index 0 --mini
            # LDPlayer above 9 has `--mini` to start as minimized window, `--hide` to start with no frontend window
            self.execute(f'"{Emulator.single_to_console(exe)}" launch --index {instance.LDPlayer_id} --mini')
        elif instance == Emulator.LDPlayerFamily:
            # ldconsole.exe launch --index 0
            self.execute(f'"{Emulator.single_to_console(exe)}" launch --index {instance.LDPlayer_id}')
        elif instance == Emulator.NoxPlayerFamily:
            # Nox.exe -clone:Nox_1
            self.execute(f'"{exe}" -clone:{instance.name}')
        elif instance == Emulator.BlueStacks5:
            # HD-Player.exe --instance Pie64
            self.execute(f'"{exe}" --instance {instance.name}')
        elif instance == Emulator.BlueStacks4:
            # Bluestacks.exe -vmname Android_1
            self.execute(f'"{exe}" -vmname {instance.name}')
        elif instance == Emulator.MEmuPlayer:
            # MEmu.exe MEmu_0
            self.execute(f'"{exe}" {instance.name}')
        else:
            raise EmulatorUnknown(f'Cannot start an unknown emulator instance: {instance}')

    def _emulator_stop(self, instance: EmulatorInstance):
        """
        Stop a emulator without error handling
        """
        exe: str = instance.emulator.path
        if instance == Emulator.MuMuPlayer:
            # MuMu6 does not have multi instance, kill one means kill all
            # Has 4 processes
            # "C:\Program Files\NemuVbox\Hypervisor\NemuHeadless.exe" --comment nemu-6.0-x64-default --startvm
            # "E:\ProgramFiles\MuMu\emulator\nemu\EmulatorShell\NemuPlayer.exe"
            # E:\ProgramFiles\MuMu\emulator\nemu\EmulatorShell\NemuService.exe
            # "C:\Program Files\NemuVbox\Hypervisor\NemuSVC.exe" -Embedding
            self.kill_process_by_regex(
                rf'('
                rf'NemuHeadless.exe'
                rf'|NemuPlayer.exe\"'
                rf'|NemuPlayer.exe$'
                rf'|NemuService.exe'
                rf'|NemuSVC.exe'
                rf')'
            )
        elif instance == Emulator.MuMuPlayerX:
            # MuMu X has 3 processes
            # "E:\ProgramFiles\MuMu9\emulator\nemu9\EmulatorShell\NemuPlayer.exe" -m nemu-12.0-x64-default -s 0 -l
            # "C:\Program Files\Muvm6Vbox\Hypervisor\Muvm6Headless.exe" --comment nemu-12.0-x64-default --startvm xxx
            # "C:\Program Files\Muvm6Vbox\Hypervisor\Muvm6SVC.exe" --Embedding
            self.kill_process_by_regex(
                rf'('
                rf'NemuPlayer.exe.*-m {instance.name}'
                rf'|Muvm6Headless.exe'
                rf'|Muvm6SVC.exe'
                rf')'
            )
        elif instance == Emulator.MuMuPlayer12:
            # MuMuManager.exe api -v 1 shutdown_player
            if instance.MuMuPlayer12_id is None:
                logger.warning(f'Cannot get MuMu instance index from name {instance.name}')
            self.execute(f'"{Emulator.single_to_console(exe)}" api -v {instance.MuMuPlayer12_id} shutdown_player')
        elif instance == Emulator.LDPlayerFamily:
            # ldconsole.exe quit --index 0
            self.execute(f'"{Emulator.single_to_console(exe)}" quit --index {instance.LDPlayer_id}')
        elif instance == Emulator.NoxPlayerFamily:
            # Nox.exe -clone:Nox_1 -quit
            self.execute(f'"{exe}" -clone:{instance.name} -quit')
        elif instance == Emulator.BlueStacks5:
            # BlueStack has 2 processes
            # C:\Program Files\BlueStacks_nxt_cn\HD-Player.exe --instance Pie64
            # C:\Program Files\BlueStacks_nxt_cn\BstkSVC.exe -Embedding
            self.kill_process_by_regex(
                rf'('
                rf'HD-Player.exe.*"--instance" "{instance.name}"'
                rf')'
            )
        elif instance == Emulator.BlueStacks4:
            # E:\Program Files (x86)\BluestacksCN\bsconsole.exe quit --name Android
            self.execute(f'"{Emulator.single_to_console(exe)}" quit --name {instance.name}')
        elif instance == Emulator.MEmuPlayer:
            # F:\Program Files\Microvirt\MEmu\memuc.exe stop -n MEmu_0
            self.execute(f'"{Emulator.single_to_console(exe)}" stop -n {instance.name}')
        else:
            raise EmulatorUnknown(f'Cannot stop an unknown emulator instance: {instance}')

    def _emulator_function_wrapper(self, func: callable):
        """
        Args:
            func (callable): _emulator_start or _emulator_stop

        Returns:
            bool: If success
        """
        try:
            func(self.emulator_instance)
            return True
        except OSError as e:
            msg = str(e)
            # OSError: [WinError 740] 请求的操作需要提升。
            if 'WinError 740' in msg:
                logger.error('To start/stop MumuAppPlayer, ALAS needs to be run as administrator')
        except EmulatorUnknown as e:
            logger.error(e)
        except Exception as e:
            logger.exception(e)

        logger.error(f'Emulator function {func.__name__}() failed')
        return False

    def emulator_start_watch(self):
        """
        Returns:
            bool: True if startup completed
                False if timeout
        """
        logger.hr('Emulator start', level=2)
        current_window = get_focused_window()
        serial = self.emulator_instance.serial
        is_mumu12 = (self.emulator_instance == Emulator.MuMuPlayer12)
        logger.info(f'Current window: {current_window}')

        def adb_connect():
            # MuMu12 tracks the live port in `serial`, other emulators keep the original behaviour
            m = self.adb_client.connect(serial if is_mumu12 else self.serial)
            if 'connected' in m:
                # Connected to 127.0.0.1:59865
                # Already connected to 127.0.0.1:59865
                return False
            elif '(10061)' in m:
                # cannot connect to 127.0.0.1:55555:
                # No connection could be made because the target machine actively refused it. (10061)
                return False
            else:
                return True

        @run_once
        def show_online(m):
            logger.info(f'Emulator online: {m}')

        @run_once
        def show_ping(m):
            logger.info(f'Command ping: {m}')

        @run_once
        def show_package(m):
            logger.info(f'Found azurlane packages: {m}')

        interval = Timer(0.5).start()
        # Give MuMu12 a moment to allocate its final port before querying MuMuManager
        mumu_refresh = Timer(2).start()
        timeout = Timer(180).start()
        new_window = 0
        while 1:
            interval.wait()
            interval.reset()
            if timeout.reached():
                logger.warning(f'Emulator start timeout')
                return False

            # Check emulator window showing up
            # logger.info([get_focused_window(), get_window_title(get_focused_window())])
            if current_window != 0 and new_window == 0:
                new_window = get_focused_window()
                if current_window != new_window:
                    logger.info(f'New window showing up: {new_window}, focus back')
                    set_focus_window(current_window)
                else:
                    new_window = 0

            # Check device connection
            devices = self.list_device().select(serial=serial)
            # logger.info(devices)
            if devices:
                device: AdbDeviceWithStatus = devices.first_or_none()
                if device.status == 'device':
                    # Emulator online
                    pass
                if device.status == 'offline':
                    self.adb_client.disconnect(serial)
                    adb_connect()
                    continue
            else:
                # Refresh MuMu12 live port during startup in case a dynamic port was assigned.
                # Only trust ports reported by detection, never write back the possibly stale
                # port from emulator_instance before the emulator is online.
                if is_mumu12 and mumu_refresh.reached():
                    mumu_refresh.reset()
                    detected = self.detect_mumu12_serial(write_config=True, allow_auto_single=False)
                    if detected and detected != serial:
                        logger.info(f'MuMu12 serial switched during startup: {serial} -> {detected}')
                        serial = detected
                # Try to connect
                adb_connect()
                continue
            show_online(devices.first_or_none())

            # Device is online on `serial`, make sure following adb commands use it
            if is_mumu12 and serial != self.serial:
                self._update_serial(serial, write_config=True)

            # Check command availability
            try:
                pong = self.adb_shell(['echo', 'pong'])
            except Exception as e:
                logger.info(e)
                continue
            show_ping(pong)

            # Check azuelane package
            packages = self.list_known_packages(show_log=False)
            if len(packages):
                pass
            else:
                continue
            show_package(packages)

            # All check passed
            break

        if new_window != 0 and new_window != current_window:
            logger.info(f'Minimize new window: {new_window}')
            minimize_window(new_window)
        if current_window:
            logger.info(f'De-flash current window: {current_window}')
            flash_window(current_window, flash=False)
        if new_window:
            logger.info(f'Flash new window: {new_window}')
            flash_window(new_window, flash=True)
        logger.info('Emulator start completed')
        return True

    def emulator_start(self):
        logger.hr('Emulator start', level=1)
        for _ in range(3):
            # Stop
            if not self._emulator_function_wrapper(self._emulator_stop):
                return False
            # Start
            # Port may change after restart, don't reuse MuMuManager results queried before it
            self.mumu12_info_cache_clear()
            if self._emulator_function_wrapper(self._emulator_start):
                if self.emulator_start_watch():
                    # Success
                    return True
                else:
                    # Start command was sent but emulator didn't come online, stop and start again
                    continue
            else:
                # Failed to start, stop and start again
                if self._emulator_function_wrapper(self._emulator_stop):
                    continue
                else:
                    return False

        logger.error('Failed to start emulator 3 times, stopped')
        return False

    def emulator_stop(self):
        logger.hr('Emulator stop', level=1)
        for _ in range(3):
            # Stop
            if self._emulator_function_wrapper(self._emulator_stop):
                # Success
                return True
            else:
                # Failed to stop, start and stop again
                if self._emulator_function_wrapper(self._emulator_start):
                    continue
                else:
                    return False

        logger.error('Failed to stop emulator 3 times, stopped')
        return False
    
if __name__ == '__main__':
    self = PlatformWindows('alas')
    d = self.emulator_instance
    print(d)