"""Directory-based discovery for Hermes installations using the legacy plugin layout."""

from mnemosyne.hosts.hermes_plugin import MnemosyneMemoryProvider, register

__all__ = ["MnemosyneMemoryProvider", "register"]
