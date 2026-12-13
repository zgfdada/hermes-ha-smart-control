"""Hermes plugin entry point. Registering does not connect to any network."""
from .ha_smart.gateway import consume


def register(ctx):
    ctx.register_hook("post_gateway_admission", consume)
