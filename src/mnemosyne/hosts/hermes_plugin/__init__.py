"""Hermes's native discovery entry point, loaded only inside a Hermes environment."""

from agent.memory_provider import MemoryProvider

from mnemosyne.hosts.hermes import HermesAdapter


class MnemosyneMemoryProvider(HermesAdapter, MemoryProvider):
    pass


def register(ctx):
    ctx.register_memory_provider(MnemosyneMemoryProvider())
