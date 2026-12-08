"""GPU "stuck" detection: memory held but (almost) no compute for a while."""

STUCK_DEFAULT_MINUTES = 30
STUCK_DEFAULT_MEM_MIB = 1024
STUCK_DEFAULT_UTIL_MAX = 5
STUCK_MAX_MINUTES = 7 * 24 * 60


def validate_gpu_stuck_settings(value) -> dict[str, dict]:
    """{"0": {"enabled": bool, "minutes": int}} keyed by GPU index."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError('gpu_stuck_settings must be an object')
    normalized = {}
    for raw_gpu, raw in value.items():
        if isinstance(raw_gpu, bool):
            raise ValueError('gpu_stuck_settings keys must be GPU indexes')
        try:
            gpu = int(raw_gpu)
        except (TypeError, ValueError):
            raise ValueError('gpu_stuck_settings keys must be GPU indexes')
        if gpu < 0:
            raise ValueError('gpu_stuck_settings keys must be GPU indexes')
        if not isinstance(raw, dict):
            raise ValueError('gpu_stuck_settings values must be objects')
        item = {}
        if 'enabled' in raw:
            if not isinstance(raw['enabled'], bool):
                raise ValueError('enabled must be boolean')
            item['enabled'] = raw['enabled']
        if 'minutes' in raw:
            minutes = raw['minutes']
            if (isinstance(minutes, bool) or not isinstance(minutes, int)
                    or not 1 <= minutes <= STUCK_MAX_MINUTES):
                raise ValueError(f'minutes must be an integer between 1 and {STUCK_MAX_MINUTES}')
            item['minutes'] = minutes
        if item:
            normalized[str(gpu)] = item
    return dict(sorted(normalized.items(), key=lambda kv: int(kv[0])))


def normalize_gpu_stuck_settings(value) -> dict[str, dict]:
    try:
        return validate_gpu_stuck_settings(value)
    except ValueError:
        return {}


def gpu_stuck_settings_for_gpu(settings: dict, gpu: int) -> dict:
    item = (settings or {}).get(str(gpu), {})
    return {
        'enabled': item.get('enabled', False) is True,
        'minutes': item.get('minutes', STUCK_DEFAULT_MINUTES),
    }


def is_gpu_idle_occupied(mem_used, util, mem_threshold_mib: int, util_max: int) -> bool:
    """Memory is held while utilization stays near zero. Unknown values never count."""
    if mem_used is None or util is None:
        return False
    return mem_used >= mem_threshold_mib and util <= util_max


def stuck_step(state: dict, occupied: bool, now: float, minutes: int) -> bool:
    """Advance one GPU's tracker; True exactly once per stuck episode.

    `state` holds `since` (when the idle-occupied stretch began) and `notified`.
    """
    if not occupied:
        state['since'] = None
        state['notified'] = False
        return False
    if state.get('since') is None:
        state['since'] = now
    if state.get('notified'):
        return False
    if now - state['since'] >= minutes * 60:
        state['notified'] = True
        return True
    return False
