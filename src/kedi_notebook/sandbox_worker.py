from __future__ import annotations

import ast
import asyncio
import builtins
import contextlib
import inspect
import io
import itertools
import json
import os
import sys
import traceback
import types
import typing
import uuid
from collections.abc import Mapping
from typing import Any

typing_extensions_module: types.ModuleType
try:
    import typing_extensions as _typing_extensions
except ImportError:  # Python 3.11+ includes the subset needed by the worker.
    typing_extensions_module = typing
else:
    typing_extensions_module = _typing_extensions

base_model_type: type[Any] | None
try:
    from pydantic import BaseModel as _BaseModel
except ImportError:
    base_model_type = None
else:
    base_model_type = _BaseModel

_REFERENCE_KEY = "__kedi_playground_ref__"  # kedi.executors.playground
_LEGACY_REFERENCE_KEY = "__kedi_notebook_ref__"  # before Kedi read references
_FUNCTION_KEY = "__kedi_playground_function__"
_PROCEDURE_KEY = "__kedi_playground_procedure__"
_MEDIA_KEY = "__kedi_media__"  # kedi.media.BRIDGE_KEY
_RESPONSE_PREFIX = "__KEDI_NOTEBOOK_RESPONSE__"
_OBJECT_REGISTRY: dict[str, Any] = {}
# Monotonic handles (never reused): evicted objects may be garbage-collected,
# so an id-based handle could later resolve to a different object.
_NEXT_HANDLE = itertools.count(1)
_MAX_OBJECT_REGISTRY = 1024
# Per procedure call in progress: the module names a tool call changed meanwhile.
_CALL_CHANGES: list[dict[str, Any]] = []
_CALL_SEQUENCE = itertools.count(1)
_WORKER_ID = uuid.uuid4().hex
# The bridge protocol keeps the process streams while user output is redirected.
_PROTOCOL_IN = sys.stdin
_PROTOCOL_OUT = sys.stdout
# Output captured by each request being handled; nested requests stack on top.
_CAPTURES: list[tuple[io.StringIO, io.StringIO]] = []
# Requests whose Python may write Kedi bindings: only changed values are sent back.
_CODE_ACTIONS = frozenset({"evaluate_inline", "execute_block", "execute_side_effects"})
# Nonce of the request being handled; every protocol reply carries it, so the
# host can tell its own replies apart from lines user code wrote to fd 1.
_CURRENT_NONCE: str | None = None


class KediProcedureError(RuntimeError):
    """A Kedi procedure called from Python failed in the notebook runtime."""


class _HostStdin(io.TextIOBase):
    """Standard input of host-runtime code. The notebook cannot answer prompts here."""

    def readable(self) -> bool:
        return True

    def read(self, size: int | None = -1, /) -> str:
        raise _stdin_unavailable()

    def readline(self, size: int | None = -1, /) -> str:
        raise _stdin_unavailable()


def _stdin_unavailable() -> EOFError:
    return EOFError(
        "Standard input is not available in the host Python runtime; "
        "use the browser runtime to answer input() prompts"
    )


class _KediProcedure:
    """Calls a Kedi procedure in the notebook runtime and waits for its result."""

    def __init__(self, name: str) -> None:
        self.__name__ = self.__qualname__ = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return _call_procedure(self.__name__, args, kwargs)

    def __repr__(self) -> str:
        return f"<Kedi procedure {self.__name__}>"


class _KediAttrDict(dict[str, Any]):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class _KediOutput(io.StringIO):
    def write(self, value: str) -> int:
        return super().write(value)


def _from_json(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {_PROCEDURE_KEY}:
            return _KediProcedure(value[_PROCEDURE_KEY])
        if set(value) == {_MEDIA_KEY}:
            try:
                from kedi.media import from_bridge
            except ImportError as exc:
                raise RuntimeError("Media values need Kedi installed in this Python") from exc
            return from_bridge(value[_MEDIA_KEY])
        if set(value) == {_FUNCTION_KEY} and isinstance(value[_FUNCTION_KEY], dict):
            # A Kedi that does not read functions sends one back as it received it.
            value = {_REFERENCE_KEY: value[_FUNCTION_KEY].get("handle")}
        if set(value) in ({_REFERENCE_KEY}, {_LEGACY_REFERENCE_KEY}):
            handle = value.get(_REFERENCE_KEY, value.get(_LEGACY_REFERENCE_KEY))
            try:
                # A use keeps the object: the least recently used one is evicted first.
                _OBJECT_REGISTRY[handle] = _OBJECT_REGISTRY.pop(handle)
            except KeyError as exc:
                raise RuntimeError("Sandbox object reference is no longer available") from exc
            return _OBJECT_REGISTRY[handle]
        return _KediAttrDict({key: _from_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_from_json(item) for item in value]
    return value


def _to_json(value: Any, _seen: frozenset[int] = frozenset()) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, _KediProcedure):
        return {_PROCEDURE_KEY: value.__name__}
    # A media value exists only once kedi.media is imported; never import Kedi here otherwise.
    media = sys.modules.get("kedi.media")
    if media is not None and isinstance(value, media.Media):
        return media.to_bridge(value)
    if callable(value):
        raise TypeError(f"Python callable {value!r} requires an opaque bridge reference")
    if isinstance(value, Mapping):
        if id(value) in _seen:
            raise TypeError("Cyclic mappings cannot cross the sandbox bridge")
        seen = _seen | {id(value)}
        if not all(isinstance(key, str) for key in value):
            raise TypeError("Sandbox mappings require string keys")
        return {key: _to_json(item, seen) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        if id(value) in _seen:
            raise TypeError("Cyclic sequences cannot cross the sandbox bridge")
        seen = _seen | {id(value)}
        return [_to_json(item, seen) for item in value]
    if hasattr(value, "__dict__") and not isinstance(value, (type, types.ModuleType)):
        if id(value) in _seen:
            raise TypeError("Cyclic objects cannot cross the sandbox bridge")
        seen = _seen | {id(value)}
        return {
            key: _to_json(item, seen)
            for key, item in vars(value).items()
            if not key.startswith("_")
        }
    raise TypeError(f"Python value {type(value).__name__} cannot cross the sandbox bridge")


def _register_object(value: Any) -> str:
    """Keep ``value`` across the bridge under one handle, evicting the least recently used."""
    for held_handle, held in _OBJECT_REGISTRY.items():
        if held is value:
            _OBJECT_REGISTRY[held_handle] = _OBJECT_REGISTRY.pop(held_handle)
            return held_handle
    handle = str(next(_NEXT_HANDLE))
    if len(_OBJECT_REGISTRY) >= _MAX_OBJECT_REGISTRY:
        _OBJECT_REGISTRY.pop(next(iter(_OBJECT_REGISTRY)))
    _OBJECT_REGISTRY[handle] = value
    return handle


def _type_descriptor(value: Any) -> dict[str, Any]:
    if value is type(None):
        return {"kind": "none"}
    if isinstance(value, type) and getattr(builtins, value.__name__, None) is value:
        return {"kind": "builtin", "name": value.__qualname__}
    if value is typing.Any:
        return {"kind": "typing", "name": "Any"}
    media = sys.modules.get("kedi.media")
    if media is not None and isinstance(value, type) and issubclass(value, media.Media):
        return {"kind": "media", "name": value.__name__}
    if (
        base_model_type is not None
        and isinstance(value, type)
        and issubclass(value, base_model_type)
    ):
        fields: list[dict[str, Any]] = []
        for name, field in value.model_fields.items():
            item = {
                "name": name,
                "annotation": _type_descriptor(field.annotation),
                "required": field.is_required(),
            }
            if field.description:
                item["description"] = field.description
            if field.examples:
                item["examples"] = _to_json(field.examples)
            if not field.is_required():
                item["default"] = _to_json(field.get_default(call_default_factory=True))
            fields.append(item)
        return {"kind": "pydantic_model", "name": value.__name__, "fields": fields}

    origin = typing.get_origin(value)
    args = typing.get_args(value)
    if origin in (typing.Union, types.UnionType):
        return {"kind": "union", "args": [_type_descriptor(arg) for arg in args]}
    if origin is typing.Literal:
        return {"kind": "literal", "values": [_to_json(arg) for arg in args]}
    if origin is not None:
        origin_descriptor = _type_descriptor(origin)
        if not args:
            return origin_descriptor
        return {
            "kind": "generic",
            "origin": origin_descriptor,
            "args": [_type_descriptor(arg) for arg in args],
        }
    raise TypeError("Python-defined types cannot cross the sandbox bridge yet")


def _run_block(namespace: dict[str, Any], code: str, sync_names: list[str]) -> Any:
    # Wrap the block as a function via the AST instead of indenting its lines:
    # indenting rewrote the contents of multi-line string literals (every
    # continuation line gained four spaces).
    tree = ast.parse(code)
    body: list[ast.stmt] = tree.body
    if sync_names:
        body = [ast.Global(names=list(sync_names)), *body]
    func = ast.FunctionDef(
        name="__kedi_wrapper__",
        args=ast.arguments(
            posonlyargs=[],
            args=[],
            vararg=None,
            kwonlyargs=[],
            kw_defaults=[],
            kwarg=None,
            defaults=[],
        ),
        body=body or [ast.Pass()],
        decorator_list=[],
    )
    module = ast.Module(body=[func], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, "<kedi-sandbox:block>", "exec"), namespace, namespace)
    wrapper = namespace.pop("__kedi_wrapper__")
    return wrapper()


def _serializable_namespace(
    namespace: Mapping[str, Any],
    names: list[str],
    installed: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Encode ``names`` for the host, leaving out values still equal to ``installed``."""
    result: dict[str, Any] = {}
    for name in names:
        if name.startswith("_") or name not in namespace:
            continue
        value = namespace[name]
        encoded = _bridge_value(value)
        if installed is None or name not in installed or installed[name] != encoded:
            result[name] = encoded
    return result


def _bridge_value(value: Any) -> Any:
    """Encode value for the host: JSON, a function the host can call, or an opaque reference.

    A class stays a reference: it is not a tool.
    """
    try:
        return _to_json(value)
    except TypeError:
        if callable(value) and not isinstance(value, type):
            return {_FUNCTION_KEY: _function_payload(value)}
        return {_REFERENCE_KEY: _register_object(value)}


def _function_payload(value: Any) -> dict[str, Any]:
    """A callable's handle, name, docstring and parameters, so Kedi can offer it as a tool."""
    payload: dict[str, Any] = {
        "handle": _register_object(value),
        "name": getattr(value, "__name__", None) or type(value).__name__,
        "doc": inspect.getdoc(value),
    }
    try:
        signature = inspect.signature(value)
    except (TypeError, ValueError):
        return payload
    try:
        hints = typing.get_type_hints(value)
    except Exception:
        hints: dict[str, Any] = {}
    parameters: list[dict[str, Any]] = []
    for parameter in signature.parameters.values():
        item: dict[str, Any] = {"name": parameter.name, "kind": parameter.kind.name}
        annotation = _annotation_descriptor(hints.get(parameter.name, parameter.annotation))
        if annotation is not None:
            item["annotation"] = annotation
        if parameter.default is not inspect.Parameter.empty:
            item["hasDefault"] = True
            try:
                item["default"] = _to_json(parameter.default)
            except TypeError:
                pass
        parameters.append(item)
    payload["parameters"] = parameters
    returns = _annotation_descriptor(hints.get("return", signature.return_annotation))
    if returns is not None:
        payload["returns"] = returns
    return payload


def _annotation_descriptor(annotation: Any) -> dict[str, Any] | None:
    """The descriptor of a parameter's type; one that cannot cross is left out."""
    if annotation is inspect.Parameter.empty or isinstance(annotation, str):
        return None
    try:
        return _type_descriptor(annotation)
    except TypeError:
        return None


def _call_function(request: Mapping[str, Any], namespace: dict[str, Any]) -> dict[str, Any]:
    """Run a call_function request: call the referenced callable with the given arguments.

    Module names the host mirrors come back when the call changed them, as after a block.
    """
    names = request.get("syncNames", [])
    before = {
        name: _bridge_value(namespace[name])
        for name in names
        if name in namespace and not name.startswith("_")
    }
    function = _from_json(request["function"])
    args = _from_json(request.get("args", []))
    kwargs = _from_json(request.get("kwargs", {}))
    result = function(*args, **kwargs)
    if inspect.isawaitable(result):
        result = _run_awaitable(result)
    changed = _serializable_namespace(namespace, names, before)
    if _CALL_CHANGES:
        _CALL_CHANGES[-1].update({name: namespace[name] for name in changed})
    return {
        "ok": True,
        "result": _bridge_value(result),
        "env": changed,
        # Concurrent calls reach the host in any order; it keeps the latest value per name.
        "sequence": _next_call_sequence(),
        "worker": _WORKER_ID,
    }


def _next_call_sequence() -> int:
    return next(_CALL_SEQUENCE)


def _run_awaitable(awaitable: Any) -> Any:
    async def wait() -> Any:
        return await awaitable

    return asyncio.run(wait())


def _send(message: Mapping[str, Any]) -> None:
    payload: Mapping[str, Any] = (
        {"nonce": _CURRENT_NONCE, **message} if _CURRENT_NONCE is not None else message
    )
    _PROTOCOL_OUT.write(_RESPONSE_PREFIX + json.dumps(payload, separators=(",", ":")) + "\n")
    _PROTOCOL_OUT.flush()


def _exchange(message: Mapping[str, Any]) -> dict[str, Any]:
    _send(message)
    line = _PROTOCOL_IN.readline()
    if not line:
        raise KediProcedureError("The notebook runtime closed during a procedure call")
    request = json.loads(line)
    if not isinstance(request, dict):
        raise TypeError("Sandbox request must be an object")
    return request


def _take(buffer: io.StringIO) -> str:
    value = buffer.getvalue()
    buffer.seek(0)
    buffer.truncate()
    return value


def _call_procedure(name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    stdout, stderr = _CAPTURES[-1]
    message = {
        "ok": True,
        "call": {"procedure": name, "args": _to_json(list(args)), "kwargs": _to_json(kwargs)},
        "stdout": _take(stdout),
        "stderr": _take(stderr),
    }
    # Like a Kedi procedure called from in-process Python, the caller keeps its own view
    # of the namespace; nested requests install the runtime's values for the procedure.
    snapshot = dict(_USER_NAMESPACE)
    _CALL_CHANGES.append({})
    try:
        reply = _exchange(message)
        while reply.get("operation") != "procedure_result":
            reply = _exchange(handle_request(reply))
    finally:
        changes = _CALL_CHANGES.pop()
        _USER_NAMESPACE.clear()
        _USER_NAMESPACE.update(snapshot)
        # A tool the procedure called changed these module names: the caller sees it, as
        # in-process Python sees a change to a shared object.
        _USER_NAMESPACE.update(changes)
        if _CALL_CHANGES:
            _CALL_CHANGES[-1].update(changes)
    if reply.get("ok") is True:
        return _from_json(reply.get("result"))
    raise KediProcedureError(f"{reply.get('errorType') or 'Error'}: {reply.get('error') or ''}")


def _initial_namespace() -> dict[str, Any]:
    return {
        "__name__": "__kedi_nsjail__",
        "__builtins__": builtins.__dict__,
        "builtins": builtins,
        "typing": typing,
        "typing_extensions": typing_extensions_module,
        **{
            name: getattr(module, name)
            for module in (typing, typing_extensions_module)
            for name in module.__all__
            if not name.startswith("_") and hasattr(module, name)
        },
    }


_USER_NAMESPACE = _initial_namespace()


def execute_request(request: Mapping[str, Any]) -> dict[str, Any]:
    installed = request.get("env", {})
    _USER_NAMESPACE.update({name: _from_json(value) for name, value in installed.items()})
    action = request["action"]
    code = request["code"]
    sync_names = request.get("syncNames", [])

    if action == "evaluate_inline":
        try:
            compiled = compile(code, "<kedi-sandbox:inline>", "eval")
            result = eval(compiled, _USER_NAMESPACE, _USER_NAMESPACE)
        except SyntaxError:
            _run_block(_USER_NAMESPACE, code, sync_names)
            result = ""
    elif action == "execute_block":
        result = _run_block(_USER_NAMESPACE, code, sync_names)
    elif action == "execute_side_effects":
        compiled = compile(code, "<kedi-sandbox:side-effects>", "exec")
        exec(compiled, _USER_NAMESPACE, _USER_NAMESPACE)
        result = None
    elif action == "execute_prelude":
        exec(
            compile(code, "<kedi-sandbox:prelude>", "exec"),
            _USER_NAMESPACE,
            _USER_NAMESPACE,
        )
        result = None
    elif action == "evaluate_type_expression":
        compiled = compile(code, "<kedi-sandbox:type>", "eval")
        value = eval(compiled, _USER_NAMESPACE, _USER_NAMESPACE)
        try:
            return {"ok": True, "result": _to_json(value), "env": {}}
        except TypeError:
            return {"ok": True, "type": _type_descriptor(value), "env": {}}
    elif action == "call_function":
        return _call_function(request, _USER_NAMESPACE)
    else:
        raise ValueError(f"Unknown sandbox action: {action!r}")

    return {
        "ok": True,
        "result": _to_json(result),
        "env": _serializable_namespace(
            _USER_NAMESPACE, sync_names, installed if action in _CODE_ACTIONS else None
        ),
    }


def handle_request(request: Mapping[str, Any]) -> dict[str, Any]:
    stdout = _KediOutput()
    stderr = _KediOutput()
    _CAPTURES.append((stdout, stderr))
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                response = execute_request(request)
            except Exception as exc:  # noqa: BLE001 - sandbox boundary serializes errors.
                response = {
                    "ok": False,
                    "errorType": type(exc).__name__,
                    "error": str(exc),
                    "traceback": traceback.format_exc(),
                }
    finally:
        _CAPTURES.pop()
    response["stdout"] = stdout.getvalue()
    response["stderr"] = stderr.getvalue()
    return response


def _reserve_protocol_input() -> None:
    """Keep the bridge's input on its own descriptor.

    Descriptor 0 then reads nothing, so neither ``input()`` nor a child process can consume
    bridge messages and block the worker.
    """
    global _PROTOCOL_IN
    _PROTOCOL_IN = os.fdopen(os.dup(0), "r", encoding="utf-8")
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdin = _HostStdin()


def main() -> None:
    global _CURRENT_NONCE
    _reserve_protocol_input()
    while line := _PROTOCOL_IN.readline():
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise TypeError("Sandbox request must be an object")
            nonce = request.get("nonce")
            _CURRENT_NONCE = nonce if isinstance(nonce, str) else None
            response = handle_request(request)
        except Exception as exc:  # noqa: BLE001 - line protocol must stay alive.
            response = {
                "ok": False,
                "errorType": type(exc).__name__,
                "error": str(exc),
                "traceback": traceback.format_exc(),
                "stdout": "",
                "stderr": "",
            }
        _send(response)


if __name__ == "__main__":
    main()
