"""Specula — ИИ-агент статической проверки требований."""

__all__ = ["main"]


def main() -> None:
    from .cli import main as _main

    _main()
