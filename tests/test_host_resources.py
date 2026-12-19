from homeplane.host_resources import HostResources


def test_cpu_uses_two_samples_and_memory_is_not_inferred():
    now = [0]
    values = iter([(100, 80, 30, 100), (200, 130, 40, 100)])
    owner = HostResources(reader=lambda: next(values), clock=lambda: now[0])
    first = owner.sample()
    assert first['available'] and first['cpu_percent'] is None
    assert owner.sample() == first  # Polls in the sample window do not invent a rate.
    now[0] = 3
    second = owner.sample()
    assert second['cpu_percent'] == 50
    assert second['memory_used_bytes'] == 40


def test_failure_and_counter_reset_do_not_reuse_old_cpu_or_memory():
    now = [0]
    values = iter([(100, 80, 30, 100), (90, 60, 40, 100), OSError(), (110, 80, 40, 100)])
    def read():
        value = next(values)
        if isinstance(value, Exception):
            raise value
        return value
    owner = HostResources(reader=read, clock=lambda: now[0])
    owner.sample()
    now[0] = 3
    assert owner.sample()['cpu_percent'] is None
    now[0] = 6
    failed = owner.sample()
    assert not failed['available'] and failed['memory_used_bytes'] is None
    now[0] = 9
    assert owner.sample()['cpu_percent'] is None


def test_invalid_memory_and_clock_rollback_fail_closed():
    now = [4]
    values = iter([(100, 80, 30, 100), (110, 90, 40, 100), (120, 100, 101, 100)])
    owner = HostResources(reader=lambda: next(values), clock=lambda: now[0])
    owner.sample()
    now[0] = 3
    assert owner.sample()['cpu_percent'] is None
    now[0] = 8
    assert not owner.sample()['available']


def test_darwin_memory_measurement_uses_vm_statistics64_revision_one():
    import ctypes
    from homeplane.host_resources import _VMStats

    # 独立构造系统头文件约定的字节布局，避免把计数或页大小当作字节数。
    raw = (ctypes.c_uint32 * 38)()
    raw[3], raw[22], raw[32], raw[35] = 30, 10, 12, 45
    assert ctypes.sizeof(_VMStats) == ctypes.sizeof(raw)
    assert _VMStats.from_buffer_copy(raw).used(16384) == 77 * 16384
    raw[22] = 90
    assert _VMStats.from_buffer_copy(raw).used(4096) == 42 * 4096


def test_darwin_host_port_released_even_when_vm_counts_are_short(monkeypatch):
    from types import SimpleNamespace
    import homeplane.host_resources as host

    calls = []

    def incomplete(port, flavor, vm, count):
        assert flavor == 4
        count._obj.value = 24
        return 0

    library = SimpleNamespace(mach_host_self=lambda: 1, host_statistics=lambda *args: 0,
                              host_statistics64=incomplete,
                              mach_port_deallocate=lambda task, port: calls.append((task, port)))
    monkeypatch.setattr(host, '_host_library', lambda: library)
    monkeypatch.setattr(host.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(host, '_task_port', lambda lib: 3)
    assert not HostResources().sample()['available']
    assert calls == [(3, 1)]
