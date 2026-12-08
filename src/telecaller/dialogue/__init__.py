"""Dialogue layer: the engine (phases, pending questions, fast path, LLM fallback), templates, rails, language.

Framework-independent on purpose (decision D02): the text simulator, the browser voice call (via one Pipecat
processor) and the tests all drive ``DialogueEngine`` directly.
"""
