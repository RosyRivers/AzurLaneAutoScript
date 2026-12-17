import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from module.device.connection import Connection
from module.device.connection_attr import ConnectionAttr
from module.device.platform.platform_base import EmulatorInfo, PlatformBase


if sys.platform != 'win32':
    pytest.skip('Windows-only MuMu12 platform tests', allow_module_level=True)

from module.device.platform.emulator_windows import Emulator, EmulatorInstance
from module.device.platform.platform_windows import PlatformWindows


class DummyMuMuPlatform(PlatformWindows):
    """Lightweight PlatformWindows harness without real ADB or registry calls."""

    def __init__(
        self,
        serial='127.0.0.1:16448',
        emulator='MuMuPlayer12',
        name='MuMuPlayer-15.0-2',
        path='',
        mumu_emus=None,
        running_exes=None,
    ):
        self.config = SimpleNamespace(
            Emulator_Serial=serial,
            EmulatorInfo_Emulator=emulator,
            EmulatorInfo_name=name,
            EmulatorInfo_path=path,
            DEVICE_OVER_HTTP=False,
        )
        self.serial = serial
        self._mumu_emus = mumu_emus or []
        self._running_exes = running_exes or []
        self.adb_client = MagicMock()

    def _iter_mumu12_emulators(self):
        return list(self._mumu_emus)

    def iter_running_emulator(self):
        return iter(self._running_exes)


def test_parse_mumu12_manager_info_multi_instance():
    raw = json.dumps({
        '1': {
            'index': '1',
            'name': 'MuMu安卓设备-1',
            'is_android_started': False,
            'is_process_started': False,
        },
        '2': {
            'index': '2',
            'name': 'MuMu安卓设备-2',
            'adb_host_ip': '127.0.0.1',
            'adb_port': 25664,
            'is_android_started': True,
            'is_process_started': True,
        },
    })
    parsed = Emulator.parse_mumu12_manager_info(raw)
    assert set(parsed.keys()) == {1, 2}
    assert parsed[1]['serial'] == ''
    assert parsed[1]['is_android_started'] is False
    assert parsed[2]['serial'] == '127.0.0.1:25664'
    assert parsed[2]['adb_port'] == 25664
    assert parsed[2]['is_android_started'] is True


def test_parse_mumu12_manager_info_single_instance_with_noise():
    raw = 'some banner line\n{"index": "0", "adb_host_ip": "127.0.0.1", "adb_port": 16384, "is_android_started": true}\ntrailing'
    parsed = Emulator.parse_mumu12_manager_info(raw)
    assert parsed[0]['serial'] == '127.0.0.1:16384'
    assert parsed[0]['is_android_started'] is True


def test_mumu_vm_config_to_serial(tmp_path):
    cfg = tmp_path / 'vm_config.json'
    cfg.write_text(json.dumps({
        'vm': {'nat': {'port_forward': {'adb': {'host_port': '16416'}}}}
    }), encoding='utf-8')
    assert Emulator.mumu_vm_config_to_serial(str(cfg)) == '127.0.0.1:16416'

    bad = tmp_path / 'bad.json'
    bad.write_text('{not json', encoding='utf-8')
    assert Emulator.mumu_vm_config_to_serial(str(bad)) == ''
    assert Emulator.mumu_vm_config_to_serial(str(tmp_path / 'missing.json')) == ''


def test_iter_mumu12_instances_priority(tmp_path, monkeypatch):
    nx_main = tmp_path / 'nx_main'
    nx_main.mkdir()
    exe = nx_main / 'MuMuNxMain.exe'
    exe.write_text('', encoding='utf-8')

    vms = tmp_path / 'vms'
    # VM 2: .nemu says 16448, MuMuManager reports live 25664
    vm2 = vms / 'MuMuPlayer-15.0-2'
    vm2.mkdir(parents=True)
    (vm2 / 'MuMuPlayer-15.0-2.nemu').write_text(
        '<Forwarding name="ADB_PORT" proto="1" hostip="127.0.0.1" hostport="16448" guestport="5555"/>',
        encoding='utf-8',
    )
    # VM 1: no .nemu, only configs/vm_config.json says 16416
    vm1_cfg = vms / 'MuMuPlayer-12.0-1' / 'configs'
    vm1_cfg.mkdir(parents=True)
    (vm1_cfg / 'vm_config.json').write_text(
        json.dumps({'vm': {'nat': {'port_forward': {'adb': {'host_port': '16416'}}}}}),
        encoding='utf-8',
    )
    # VM 0: neither .nemu nor vm_config.json -> fallback formula 16384
    (vms / 'MuMuPlayer-12.0-0').mkdir(parents=True)

    emu = Emulator(str(exe))
    monkeypatch.setattr(
        emu,
        'get_mumu12_instances_info',
        lambda timeout=5.0: {
            1: {'index': 1, 'serial': '', 'is_android_started': False, 'is_process_started': False},
            2: {'index': 2, 'serial': '127.0.0.1:25664', 'is_android_started': True, 'is_process_started': True},
        },
    )

    instances = {inst.name: inst.serial for inst in emu.iter_instances()}
    assert instances == {
        'MuMuPlayer-15.0-2': '127.0.0.1:25664',
        'MuMuPlayer-12.0-1': '127.0.0.1:16416',
        'MuMuPlayer-12.0-0': '127.0.0.1:16384',
    }


def test_detect_mumu12_serial_bidirectional_update_and_writeback():
    fake_emu = MagicMock(spec=Emulator)
    fake_emu.path = 'D:/MuMu/nx_main/MuMuNxMain.exe'
    fake_emu.get_mumu12_instances_info.return_value = {
        2: {'index': 2, 'serial': '127.0.0.1:25664', 'is_android_started': True, 'is_process_started': True},
    }

    # 16448 -> 25664
    p = DummyMuMuPlatform(serial='127.0.0.1:16448', mumu_emus=[fake_emu])
    assert p.port == 16448
    assert p.is_mumu12_family is True

    detected = p.detect_mumu12_serial(write_config=True)
    assert detected == '127.0.0.1:25664'
    assert p.serial == '127.0.0.1:25664'
    assert p.config.Emulator_Serial == '127.0.0.1:25664'
    assert p.port == 25664
    assert p.is_mumu12_family is True
    assert p.is_mumu_family is True

    # 25664 -> 16448 (jump back after reboot)
    fake_emu.get_mumu12_instances_info.return_value = {
        2: {'index': 2, 'serial': '127.0.0.1:16448', 'is_android_started': True, 'is_process_started': True},
    }
    detected = p.detect_mumu12_serial(write_config=True)
    assert detected == '127.0.0.1:16448'
    assert p.serial == '127.0.0.1:16448'
    assert p.config.Emulator_Serial == '127.0.0.1:16448'
    assert p.port == 16448


def test_detect_mumu12_serial_stopped_vs_manager_failure():
    fake_emu = MagicMock(spec=Emulator)
    fake_emu.path = 'D:/MuMu/nx_main/MuMuNxMain.exe'

    # Case 1: MuMuManager explicitly reports instance 2 is stopped -> return None, do not mutate serial
    fake_emu.get_mumu12_instances_info.return_value = {
        2: {'index': 2, 'serial': '', 'is_android_started': False, 'is_process_started': False},
    }
    p = DummyMuMuPlatform(serial='127.0.0.1:25664', mumu_emus=[fake_emu])
    assert p.detect_mumu12_serial(write_config=True) is None
    assert p.serial == '127.0.0.1:25664'

    # Case 2: MuMuManager failed ({}) -> fall back to VM config files without re-calling MuMuManager
    fake_emu.get_mumu12_instances_info.return_value = {}
    fake_emu._iter_mumu12_instances.return_value = [
        EmulatorInstance(serial='127.0.0.1:16448', name='MuMuPlayer-15.0-2', path=fake_emu.path),
    ]
    detected = p.detect_mumu12_serial(write_config=True)
    assert detected == '127.0.0.1:16448'
    assert p.serial == '127.0.0.1:16448'
    assert p.config.Emulator_Serial == '127.0.0.1:16448'
    fake_emu._iter_mumu12_instances.assert_called_once_with(mumu_info={})


def test_detect_mumu12_serial_ignores_non_mumu_serials():
    fake_emu = MagicMock(spec=Emulator)
    fake_emu.path = 'D:/MuMu/nx_main/MuMuNxMain.exe'
    fake_emu.get_mumu12_instances_info.return_value = {
        2: {'index': 2, 'serial': '127.0.0.1:25664', 'is_android_started': True, 'is_process_started': True},
    }
    for non_mumu in ('127.0.0.1:5555', 'emulator-5554', '192.168.1.5:5555', 'https://example.com', '127.0.0.1:62001'):
        p = DummyMuMuPlatform(serial=non_mumu, mumu_emus=[fake_emu])
        assert p.detect_mumu12_serial(write_config=True) is None
        assert p.serial == non_mumu
        assert p.is_mumu12_family is False


def test_detect_mumu12_serial_auto_single_instance():
    fake_emu = MagicMock(spec=Emulator)
    fake_emu.path = 'D:/MuMu/nx_main/MuMuNxMain.exe'
    fake_emu.get_mumu12_instances_info.return_value = {
        1: {'index': 1, 'serial': '', 'is_android_started': False, 'is_process_started': False},
        2: {'index': 2, 'serial': '127.0.0.1:25664', 'is_android_started': True, 'is_process_started': True},
    }

    # Auto with only MuMu running -> selects 25664
    p = DummyMuMuPlatform(
        serial='auto',
        emulator='auto',
        name='',
        mumu_emus=[fake_emu],
        running_exes=['D:/MuMu/nx_main/MuMuNxMain.exe'],
    )
    assert p.detect_mumu12_serial(write_config=True, allow_auto_single=False) is None
    assert p.detect_mumu12_serial(write_config=True, allow_auto_single=True) == '127.0.0.1:25664'
    assert p.config.Emulator_Serial == '127.0.0.1:25664'

    # Auto with LDPlayer also running -> refuses to guess
    p2 = DummyMuMuPlatform(
        serial='auto',
        emulator='auto',
        name='',
        mumu_emus=[fake_emu],
        running_exes=['D:/MuMu/nx_main/MuMuNxMain.exe', 'D:/LDPlayer9/dnplayer.exe'],
    )
    assert p2.detect_mumu12_serial(write_config=True, allow_auto_single=True) is None
    assert p2.serial == 'auto'

    # Auto with 2 MuMu instances running -> refuses to guess
    fake_emu.get_mumu12_instances_info.return_value = {
        1: {'index': 1, 'serial': '127.0.0.1:16416', 'is_android_started': True, 'is_process_started': True},
        2: {'index': 2, 'serial': '127.0.0.1:25664', 'is_android_started': True, 'is_process_started': True},
    }
    p3 = DummyMuMuPlatform(
        serial='auto',
        emulator='auto',
        name='',
        mumu_emus=[fake_emu],
        running_exes=['D:/MuMu/nx_main/MuMuNxMain.exe'],
    )
    assert p3.detect_mumu12_serial(write_config=True, allow_auto_single=True) is None


def test_find_emulator_instance_mumu12_fallback_on_stale_serial():
    path = 'D:/MuMu/nx_main/MuMuNxMain.exe'
    inst2 = EmulatorInstance(serial='127.0.0.1:16448', name='MuMuPlayer-15.0-2', path=path)
    p = DummyMuMuPlatform(serial='127.0.0.1:25664', name='MuMuPlayer-15.0-2', path=path)
    p.__dict__['all_emulator_instances'] = [inst2]

    found = p.find_emulator_instance(
        serial='127.0.0.1:25664',
        name='MuMuPlayer-15.0-2',
        path=path,
        emulator='MuMuPlayer12',
    )
    assert found == inst2

    # Also match by serial_to_id when name is empty and VM port jumped to 25664
    inst2_dyn = EmulatorInstance(serial='127.0.0.1:25664', name='MuMuPlayer-15.0-2', path=path)
    p.__dict__['all_emulator_instances'] = [inst2_dyn]
    found2 = p.find_emulator_instance(
        serial='127.0.0.1:16448',
        name='',
        path='',
        emulator='',
    )
    assert found2 == inst2_dyn


def test_adb_connect_recovers_on_10061_via_mumu12_detection():
    fake_emu = MagicMock(spec=Emulator)
    fake_emu.path = 'D:/MuMu/nx_main/MuMuNxMain.exe'
    fake_emu.get_mumu12_instances_info.return_value = {
        2: {'index': 2, 'serial': '127.0.0.1:25664', 'is_android_started': True, 'is_process_started': True},
    }

    p = DummyMuMuPlatform(serial='127.0.0.1:16448', mumu_emus=[fake_emu])
    p.list_device = MagicMock(return_value=[])
    p.adb_client.connect.side_effect = [
        'cannot connect to 127.0.0.1:16448: (10061)',
        'connected to 127.0.0.1:25664',
    ]

    assert p.adb_connect(wait_device=False) is True
    assert p.serial == '127.0.0.1:25664'
    assert p.config.Emulator_Serial == '127.0.0.1:25664'
    assert p.adb_client.connect.call_args_list[0][0] == ('127.0.0.1:16448',)
    assert p.adb_client.connect.call_args_list[1][0] == ('127.0.0.1:25664',)
