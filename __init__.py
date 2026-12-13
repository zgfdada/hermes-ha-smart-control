"""Hermes plugin entry point. Registering does not connect to any network."""
from .ha_smart.gateway import consume, transcript
from .ha_smart.short_voice import configure


def register(ctx):
    ctx.register_hook("post_gateway_admission", consume)
    ctx.register_hook("pre_llm_call", transcript)
    configure()
