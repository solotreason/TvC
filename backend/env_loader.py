"""
Shared environment (.env) loader and structured logging setup for TvC backend modules.
"""
import logging
import os


def load_env_if_needed() -> None:
    """Loads key=value pairs from repo-root .env into os.environ without overwriting existing vars."""
    root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_file = os.path.join(root_dir, ".env")
    if os.path.exists(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip("'").strip('"')
                        if k and k not in os.environ:
                            os.environ[k] = v
        except Exception:
            pass


def configure_logging(level: int = logging.INFO) -> None:
    """Configures consistent structured logging across all tvc.* loggers once."""
    root_tvc = logging.getLogger("tvc")
    if not root_tvc.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%H:%M:%S")
        )
        root_tvc.addHandler(handler)
    root_tvc.setLevel(level)
    root_tvc.propagate = False
