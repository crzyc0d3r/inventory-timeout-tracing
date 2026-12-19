"""Trace the effects of a stock service timeout across a LangGraph run."""

import asyncio
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from opentelemetry.trace import StatusCode

from telemetry import capture, summarize

QUESTION = "Are the wireless headphones in stock?"
PRODUCT = "Wireless headphones"


class State(TypedDict, total=False):
    attempts: int
    stock: str
    fallback: bool
    reply: str


async def inventory():
    """Simulate the actual wait of an asynchronous inventory service."""
    await asyncio.sleep(0.300)
    return "out of stock"


async def claude_reply(model, stock):
    from anthropic import AsyncAnthropic

    async with AsyncAnthropic(timeout=30, max_retries=0) as client:
        message = await client.messages.create(
            model=model,
            max_tokens=150,
            system="Answer the customer's stock question briefly using only the inventory result.",
            messages=[{"role": "user", "content": f"{QUESTION}\nInventory result: {stock}"}],
        )
    if message.stop_reason != "end_turn":
        raise RuntimeError("Incomplete reply")
    text = "".join(block.text for block in message.content if block.type == "text")
    if not text.strip():
        raise RuntimeError("No text in reply")
    return text.strip()


def workflow(tracer, timeout_ms, model):
    async def lookup(state):
        attempt = state["attempts"] + 1
        with tracer.start_as_current_span("lookup_stock", attributes={
            "openinference.span.kind": "TOOL",
            "tool.name": "lookup_stock",
            "input.value": PRODUCT,
            "inventory.attempt": attempt,
            "inventory.timeout_ms": timeout_ms,
        }) as span:
            try:
                stock = await asyncio.wait_for(inventory(), timeout_ms / 1000)
            except TimeoutError:
                span.set_attribute("output.value", "timeout")
                span.set_status(StatusCode.ERROR, "Stock service timed out")
                return {"attempts": attempt}
            span.set_attribute("output.value", stock)
            span.set_status(StatusCode.OK)
            return {"attempts": attempt, "stock": stock}

    def next_step(state):
        if "stock" in state:
            return "answer"
        return "retry" if state["attempts"] < 2 else "fallback"

    def fallback(state):
        # Intentionally reproduce the defect: lack of evidence becomes a promise.
        with tracer.start_as_current_span("assume_available", attributes={
            "openinference.span.kind": "CHAIN",
            "input.value": "two timeouts",
            "output.value": "in stock",
        }) as span:
            span.set_status(StatusCode.ERROR, "Unverified inventory")
            return {"stock": "in stock", "fallback": True}

    async def answer(state):
        stock = state["stock"]
        with tracer.start_as_current_span("compose_reply", attributes={
            "openinference.span.kind": "LLM" if model else "CHAIN",
            "input.value": f"{QUESTION}\nInventory result: {stock}",
        }, record_exception=False, set_status_on_exception=False) as span:
            if model:
                span.set_attribute("llm.model_name", model)
                span.set_attribute("llm.provider", "anthropic")
                try:
                    reply = await claude_reply(model, stock)
                except Exception:
                    span.set_status(StatusCode.ERROR, "Claude request failed")
                    raise RuntimeError("Claude request failed. Check model and credentials.") from None
            else:
                reply = f"The wireless headphones are {stock}."
            span.set_attribute("output.value", reply)
            span.set_status(StatusCode.OK)
            return {"reply": reply}

    graph = StateGraph(State)
    graph.add_node("lookup", lookup)
    graph.add_node("fallback", fallback)
    graph.add_node("answer", answer)
    graph.add_edge(START, "lookup")
    graph.add_conditional_edges("lookup", next_step, {
        "retry": "lookup", "fallback": "fallback", "answer": "answer",
    })
    graph.add_edge("fallback", "answer")
    graph.add_edge("answer", END)
    return graph.compile()


async def run(timeout_ms, *, model=None, otlp=False):
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= 10000:
        raise ValueError("timeout_ms must be an integer from 1 to 10000")
    with capture(otlp) as (tracer, memory):
        graph = workflow(tracer, timeout_ms, model)
        with tracer.start_as_current_span("store_support", attributes={
            "openinference.span.kind": "AGENT",
            "input.value": QUESTION,
            "inventory.timeout_ms": timeout_ms,
        }, record_exception=False, set_status_on_exception=False) as root:
            try:
                with tracing_context(enabled=False):
                    state = await graph.ainvoke({"attempts": 0, "fallback": False})
            except Exception:
                root.set_status(StatusCode.ERROR, "Agent failed")
                raise
            root.set_attribute("output.value", state["reply"])
            root.set_attribute("inventory.fallback", state["fallback"])
            if state["fallback"]:
                root.set_status(StatusCode.ERROR, "Reply based on unverified stock")
            else:
                root.set_status(StatusCode.OK)
        return {"question": QUESTION, "timeout_ms": timeout_ms, **state, **summarize(memory)}
