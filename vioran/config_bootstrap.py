import copy
import os
import secrets
import string
from typing import Optional, Tuple

from werkzeug.security import generate_password_hash
from vioran.storage import DEFAULT_CONFIG, config_path, default_config, mutate_config_file, runtime_dir, save_config_file
from vioran.database import database_path


def _generate_password(length: int = 12) -> str:
    alphabet = string.ascii_letters + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(length))


def ensure_config(script_dir: str, *, initial_password: Optional[str] = None) -> Tuple[dict, Optional[str]]:
    os.makedirs(runtime_dir(script_dir), exist_ok=True)
    path = config_path(script_dir)

    if not os.path.exists(database_path(path)):
        password = initial_password or _generate_password()
        cfg = default_config()
        cfg['password_hash'] = generate_password_hash(password)
        cfg['secret_key'] = os.urandom(32).hex()
        cfg['agent_token'] = secrets.token_urlsafe(32)
        cfg['node_id'] = f"node_{secrets.token_hex(8)}"
        save_config_file(path, cfg)
        return cfg, password

    generated = {}

    def fill_missing(cfg):
        if not cfg.get('password_hash'):
            generated['password'] = initial_password or _generate_password()
            cfg['password_hash'] = generate_password_hash(generated['password'])
        if not cfg.get('secret_key'):
            cfg['secret_key'] = os.urandom(32).hex()
        if not cfg.get('agent_token'):
            cfg['agent_token'] = secrets.token_urlsafe(32)
        if not cfg.get('node_id'):
            cfg['node_id'] = f"node_{secrets.token_hex(8)}"
        defaults = default_config()
        for key in DEFAULT_CONFIG:
            if key not in cfg:
                cfg[key] = defaults[key]
        return copy.deepcopy(cfg)

    # One transaction so a concurrent task-state write cannot be clobbered.
    cfg = mutate_config_file(path, fill_missing)
    return cfg, generated.get('password')
