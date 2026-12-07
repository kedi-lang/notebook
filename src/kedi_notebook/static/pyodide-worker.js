import { loadPyodide } from "./vendor/pyodide/pyodide.mjs";
import {
  OPTIONAL_PACKAGES,
  UNSUPPORTED_PACKAGES,
  codeUsesPackage,
} from "./optional-packages.js";

const PYODIDE_INDEX_URL = new URL("./vendor/pyodide/", import.meta.url).href;

const pyodidePromise = initializePyodide();
void pyodidePromise.then(
  () => self.postMessage({ type: "ready" }),
  (error) =>
    self.postMessage({
      type: "ready_error",
      error: error?.message || String(error),
    }),
);
const STDIN_HEADER_BYTES = 16;
const STDIN_CAPACITY = 1024 * 1024;
const EXCHANGE_HEADER_BYTES = 8;
const loadedOptionalPackages = new Set();
let activeRequestId = null;

const TERMINAL_DRIVER = String.raw`
import importlib.metadata
import json
import shlex
import traceback

import micropip


def _browser_terminal_request(command):
    tokens = shlex.split(command)
    if not tokens:
        raise ValueError("Terminal command cannot be empty")

    prefix = tokens[:]
    if len(prefix) >= 3 and prefix[:3] in (["python", "-m", "pip"], ["python3", "-m", "pip"]):
        prefix = ["pip", *prefix[3:]]
    if len(prefix) >= 2 and prefix[:2] == ["uv", "pip"]:
        prefix = ["pip", *prefix[2:]]

    if prefix[:2] in (["pip", "install"], ["uv", "add"]):
        packages = []
        for token in prefix[2:]:
            if token in {"-q", "--quiet", "-U", "--upgrade"}:
                continue
            if token.startswith("-"):
                raise ValueError(
                    f"Browser terminal does not support option {token!r}"
                )
            packages.append(token)
        if not packages:
            raise ValueError("Package installation requires at least one package")
        return {"kind": "install", "packages": packages, "uv": prefix[0] == "uv"}

    if prefix == ["pip", "list"]:
        return {"kind": "list"}
    if prefix[0] == "echo":
        return {"kind": "echo", "value": " ".join(prefix[1:])}
    if prefix == ["pwd"]:
        return {"kind": "pwd"}
    raise ValueError(
        "Browser terminal supports !pip install, !uv add, !pip list, !echo, and !pwd"
    )


try:
    __kedi_terminal = _browser_terminal_request(
        json.loads(__kedi_terminal_command_json)
    )
    if __kedi_terminal["kind"] == "install":
        __kedi_installing = (
            "Installing " + ", ".join(__kedi_terminal["packages"]) + "...\n"
        )
        kediStreamOutput("stdout", __kedi_installing)
        await micropip.install(__kedi_terminal["packages"])
        __kedi_note = (
            " Project files are unchanged."
            if __kedi_terminal["uv"]
            else ""
        )
        __kedi_output = (
            "Installed "
            + ", ".join(__kedi_terminal["packages"])
            + " in the browser runtime."
            + __kedi_note
            + "\n"
        )
        kediStreamOutput("stdout", __kedi_output)
        # The response stdout must be the full output, not just the final
        # line: the host strips the already-streamed prefix from it, so a
        # partial stdout made "Installed ..." appear twice.
        __kedi_terminal_response = {
            "ok": True,
            "stdout": __kedi_installing + __kedi_output,
            "stderr": "",
        }
    elif __kedi_terminal["kind"] == "list":
        __kedi_rows = sorted(
            (dist.metadata["Name"] or "", dist.version)
            for dist in importlib.metadata.distributions()
        )
        __kedi_output = "\n".join(f"{name} {version}" for name, version in __kedi_rows) + "\n"
        kediStreamOutput("stdout", __kedi_output)
        __kedi_terminal_response = {
            "ok": True,
            "stdout": __kedi_output,
            "stderr": "",
        }
    elif __kedi_terminal["kind"] == "echo":
        __kedi_output = __kedi_terminal["value"] + "\n"
        kediStreamOutput("stdout", __kedi_output)
        __kedi_terminal_response = {
            "ok": True,
            "stdout": __kedi_output,
            "stderr": "",
        }
    else:
        __kedi_output = "/home/pyodide\n"
        kediStreamOutput("stdout", __kedi_output)
        __kedi_terminal_response = {
            "ok": True,
            "stdout": __kedi_output,
            "stderr": "",
        }
except Exception as exc:
    __kedi_terminal_response = {
        "ok": False,
        "errorType": type(exc).__name__,
        "error": str(exc),
        "traceback": traceback.format_exc(),
        "stdout": "",
        "stderr": "",
    }

json.dumps(__kedi_terminal_response)
`;

async function initializePyodide() {
  self.postMessage({ type: "status", message: "Loading Python runtime" });
  const pyodide = await loadPyodide({ indexURL: PYODIDE_INDEX_URL });
  self.postMessage({ type: "status", message: "Loading Pydantic" });
  await pyodide.loadPackage(["micropip", "pydantic"]);
  pyodide.runPython(DRIVER_SETUP);
  return pyodide;
}

async function ensureOptionalPackages(pyodide, request) {
  // Check the cell code only: a mention in a string, comment or variable
  // name (or an env value) must not trigger an install or an error.
  const code = typeof request?.code === "string" ? request.code : "";
  for (const name of UNSUPPORTED_PACKAGES) {
    if (codeUsesPackage(code, name)) {
      throw new Error(
        `${name} is not supported by the Pyodide runtime; use server sandbox execution`,
      );
    }
  }
  for (const name of OPTIONAL_PACKAGES) {
    if (codeUsesPackage(code, name)) {
      await installLogfire(pyodide);
    }
  }
}

async function installLogfire(pyodide) {
  if (loadedOptionalPackages.has("logfire")) {
    return;
  }
  self.postMessage({ type: "status", message: "Loading Logfire" });
  await pyodide.loadPackage("pygments");
  await pyodide.runPythonAsync(`
import micropip
await micropip.install([
    "protobuf==6.33.5",
    "opentelemetry-api==1.41.1",
    "opentelemetry-sdk==1.41.1",
    "opentelemetry-exporter-otlp-proto-http==1.41.1",
    "opentelemetry-instrumentation==0.62b1",
    "opentelemetry-semantic-conventions==0.62b1",
    "logfire==4.33.0",
])
import logfire
`);
  loadedOptionalPackages.add("logfire");
}

globalThis.kediStreamOutput = (stream, text) => {
  self.postMessage({
    type: "stream",
    id: activeRequestId,
    stream: String(stream),
    text: String(text),
  });
};

// Sends a message for the active request and blocks until the runtime's next request.
// Python uses it to call Kedi procedures. The page owns the notebook connection, so it
// first reports the reply's length, then copies the reply into a buffer of that size.
globalThis.kediExchange = (messageJson) => {
  if (typeof SharedArrayBuffer === "undefined" || !self.crossOriginIsolated) {
    throw new Error(
      "Calling Kedi procedures from Python requires a cross-origin isolated notebook response",
    );
  }
  const control = new Int32Array(new SharedArrayBuffer(EXCHANGE_HEADER_BYTES));
  self.postMessage({
    type: "exchange",
    id: activeRequestId,
    message: JSON.parse(String(messageJson)),
    control: control.buffer,
  });
  waitForExchange(control, 1);
  const data = new SharedArrayBuffer(Atomics.load(control, 1));
  Atomics.store(control, 0, 0);
  self.postMessage({
    type: "exchange_data",
    id: activeRequestId,
    data,
    control: control.buffer,
  });
  waitForExchange(control, 2);
  return new TextDecoder().decode(new Uint8Array(data).slice());
};

function waitForExchange(control, expected) {
  Atomics.wait(control, 0, 0);
  const state = Atomics.load(control, 0);
  if (state === 3) {
    throw new Error("The notebook runtime cancelled the procedure call");
  }
  if (state !== expected) {
    throw new Error(`Invalid procedure call state: ${state}`);
  }
}

function readStdin() {
  if (typeof SharedArrayBuffer === "undefined" || !self.crossOriginIsolated) {
    throw new Error(
      "Interactive stdin requires a cross-origin isolated notebook response",
    );
  }

  const buffer = new SharedArrayBuffer(STDIN_HEADER_BYTES + STDIN_CAPACITY);
  const control = new Int32Array(
    buffer,
    0,
    STDIN_HEADER_BYTES / Int32Array.BYTES_PER_ELEMENT,
  );
  self.postMessage({ type: "stdin", id: activeRequestId, buffer });
  Atomics.wait(control, 0, 0);

  const state = Atomics.load(control, 0);
  if (state === 2) {
    return undefined;
  }
  if (state === 3) {
    throw new Error("Standard input was cancelled");
  }
  if (state !== 1) {
    throw new Error(`Invalid standard input state: ${state}`);
  }

  const length = Atomics.load(control, 1);
  if (length < 0 || length > STDIN_CAPACITY) {
    throw new Error("Invalid standard input length");
  }
  return new Uint8Array(buffer, STDIN_HEADER_BYTES, length);
}

const DRIVER_SETUP = String.raw`
import ast
import builtins
import contextlib
import inspect
import io
import json
import traceback
import types
import typing
import typing_extensions
import uuid

from js import kediExchange, kediStreamOutput
from pydantic import BaseModel

_REFERENCE_KEY = "__kedi_playground_ref__"  # kedi.executors.playground
_LEGACY_REFERENCE_KEY = "__kedi_notebook_ref__"  # before Kedi read references
_FUNCTION_KEY = "__kedi_playground_function__"
_PROCEDURE_KEY = "__kedi_playground_procedure__"
_OBJECT_REGISTRY = globals().setdefault("__kedi_object_registry", {})
# Monotonic handles (never reused): evicted objects may be garbage-collected,
# so an id-based handle could later resolve to a different object.
_NEXT_HANDLE = globals().setdefault("__kedi_object_registry_next", [1])
_MAX_OBJECT_REGISTRY = 1024
# Per procedure call in progress: the module names a tool call changed meanwhile.
_CALL_CHANGES = []
_CALL_SEQUENCE = globals().setdefault("__kedi_call_sequence", [0])
_WORKER_ID = globals().setdefault("__kedi_worker_id", uuid.uuid4().hex)
# Output captured by each request being handled; nested requests stack on top.
_CAPTURES = []
# Requests whose Python may write Kedi bindings: only changed values are sent back.
_CODE_ACTIONS = frozenset({"evaluate_inline", "execute_block", "execute_side_effects"})


class KediProcedureError(RuntimeError):
    """A Kedi procedure called from Python failed in the notebook runtime."""


class _KediProcedure:
    """Calls a Kedi procedure in the notebook runtime and waits for its result."""

    def __init__(self, name):
        self.__name__ = self.__qualname__ = name

    def __call__(self, *args, **kwargs):
        return _call_procedure(self.__name__, args, kwargs)

    def __repr__(self):
        return f"<Kedi procedure {self.__name__}>"


class _KediAttrDict(dict):
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _from_json(value):
    if isinstance(value, dict):
        if set(value) == {_PROCEDURE_KEY}:
            return _KediProcedure(value[_PROCEDURE_KEY])
        if set(value) == {_FUNCTION_KEY} and isinstance(value[_FUNCTION_KEY], dict):
            # A Kedi that does not read functions sends one back as it received it.
            value = {_REFERENCE_KEY: value[_FUNCTION_KEY].get("handle")}
        if set(value) in ({_REFERENCE_KEY}, {_LEGACY_REFERENCE_KEY}):
            handle = value.get(_REFERENCE_KEY, value.get(_LEGACY_REFERENCE_KEY))
            try:
                # A use keeps the object: the least recently used one is evicted first.
                _OBJECT_REGISTRY[handle] = _OBJECT_REGISTRY.pop(handle)
            except KeyError as exc:
                raise RuntimeError("Playground object reference is no longer available") from exc
            return _OBJECT_REGISTRY[handle]
        return _KediAttrDict({key: _from_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_from_json(item) for item in value]
    return value


class _KediOutput(io.StringIO):
    def __init__(self, stream):
        super().__init__()
        self._stream = stream

    def write(self, value):
        written = super().write(value)
        if value:
            kediStreamOutput(self._stream, value)
        return written


def _to_json(value, _seen=frozenset()):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, _KediProcedure):
        return {_PROCEDURE_KEY: value.__name__}
    if callable(value):
        raise TypeError(f"Python callable {value!r} requires an opaque bridge reference")
    if isinstance(value, dict):
        if id(value) in _seen:
            raise TypeError("Cyclic mappings cannot cross the notebook bridge")
        seen = _seen | {id(value)}
        if not all(isinstance(key, str) for key in value):
            raise TypeError("Playground mappings require string keys")
        return {key: _to_json(item, seen) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        if id(value) in _seen:
            raise TypeError("Cyclic sequences cannot cross the notebook bridge")
        seen = _seen | {id(value)}
        return [_to_json(item, seen) for item in value]
    if hasattr(value, "__dict__") and not isinstance(value, (type, types.ModuleType)):
        if id(value) in _seen:
            raise TypeError("Cyclic objects cannot cross the notebook bridge")
        seen = _seen | {id(value)}
        return {
            key: _to_json(item, seen)
            for key, item in vars(value).items()
            if not key.startswith("_")
        }
    raise TypeError(f"Python value {type(value).__name__} cannot cross the notebook bridge")


def _register_object(value):
    """Keep value across the bridge under one handle, evicting the least recently used."""
    for held_handle, held in _OBJECT_REGISTRY.items():
        if held is value:
            _OBJECT_REGISTRY[held_handle] = _OBJECT_REGISTRY.pop(held_handle)
            return held_handle
    handle = str(_NEXT_HANDLE[0])
    _NEXT_HANDLE[0] += 1
    if len(_OBJECT_REGISTRY) >= _MAX_OBJECT_REGISTRY:
        _OBJECT_REGISTRY.pop(next(iter(_OBJECT_REGISTRY)))
    _OBJECT_REGISTRY[handle] = value
    return handle


def _type_descriptor(value):
    if value is type(None):
        return {"kind": "none"}
    if isinstance(value, type) and getattr(builtins, value.__name__, None) is value:
        return {"kind": "builtin", "name": value.__qualname__}
    if value is typing.Any:
        return {"kind": "typing", "name": "Any"}
    if isinstance(value, type) and issubclass(value, BaseModel):
        fields = []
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
                item["default"] = _to_json(
                    field.get_default(call_default_factory=True)
                )
            fields.append(item)
        return {
            "kind": "pydantic_model",
            "name": value.__name__,
            "fields": fields,
        }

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
    raise TypeError("Python-defined types cannot cross the notebook bridge yet")


def _run_block(namespace, code, sync_names):
    # Wrap the block as a function via the AST instead of indenting its lines:
    # indenting rewrote the contents of multi-line string literals (every
    # continuation line gained four spaces).
    tree = ast.parse(code)
    body = tree.body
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
    exec(compile(module, "<kedi-pyodide:block>", "exec"), namespace, namespace)
    wrapper = namespace.pop("__kedi_wrapper__")
    return wrapper()


def _serializable_namespace(namespace, names, installed=None):
    """Encode names for the host, leaving out values still equal to installed."""
    result = {}
    for name in names:
        if name.startswith("_") or name not in namespace:
            continue
        value = namespace[name]
        encoded = _bridge_value(value)
        if installed is None or name not in installed or installed[name] != encoded:
            result[name] = encoded
    return result


def _bridge_value(value):
    """Encode value for the host: JSON, a function the host can call, or an opaque reference.

    A class stays a reference: it is not a tool.
    """
    try:
        return _to_json(value)
    except TypeError:
        if callable(value) and not isinstance(value, type):
            return {_FUNCTION_KEY: _function_payload(value)}
        return {_REFERENCE_KEY: _register_object(value)}


def _function_payload(value):
    """A callable's handle, name, docstring and parameters, so Kedi can offer it as a tool."""
    payload = {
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
        hints = {}
    parameters = []
    for parameter in signature.parameters.values():
        item = {"name": parameter.name, "kind": parameter.kind.name}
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


def _annotation_descriptor(annotation):
    """The descriptor of a parameter's type; one that cannot cross is left out."""
    if annotation is inspect.Parameter.empty or isinstance(annotation, str):
        return None
    try:
        return _type_descriptor(annotation)
    except TypeError:
        return None


def _call_function(request, namespace):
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


def _next_call_sequence():
    _CALL_SEQUENCE[0] += 1
    return _CALL_SEQUENCE[0]


def _run_awaitable(awaitable):
    # Requests run synchronously (pyodide.runPython), so the worker cannot wait for one.
    close = getattr(awaitable, "close", None)
    if close is not None:
        close()
    raise TypeError(
        "The browser runtime cannot wait for an async function; "
        "use a synchronous function, or the host Python runtime"
    )


def _take(buffer):
    value = buffer.getvalue()
    buffer.seek(0)
    buffer.truncate()
    return value


def _call_procedure(name, args, kwargs):
    stdout, stderr = _CAPTURES[-1]
    message = {
        "ok": True,
        "call": {"procedure": name, "args": _to_json(list(args)), "kwargs": _to_json(kwargs)},
        "stdout": _take(stdout),
        "stderr": _take(stderr),
    }
    # Like a Kedi procedure called from in-process Python, the caller keeps its own view
    # of the namespace; nested requests install the runtime's values for the procedure.
    namespace = globals()["__kedi_user_namespace"]
    snapshot = dict(namespace)
    _CALL_CHANGES.append({})
    try:
        reply = json.loads(kediExchange(json.dumps(message)))
        while reply.get("operation") != "procedure_result":
            reply = json.loads(kediExchange(json.dumps(_handle_kedi_request(reply))))
    finally:
        changes = _CALL_CHANGES.pop()
        namespace.clear()
        namespace.update(snapshot)
        # A tool the procedure called changed these module names: the caller sees it, as
        # in-process Python sees a change to a shared object.
        namespace.update(changes)
        if _CALL_CHANGES:
            _CALL_CHANGES[-1].update(changes)
    if reply.get("ok") is True:
        return _from_json(reply.get("result"))
    raise KediProcedureError(f"{reply.get('errorType') or 'Error'}: {reply.get('error') or ''}")


def _execute_kedi_request(request):
    namespace = globals().setdefault(
        "__kedi_user_namespace",
        {
            "__name__": "__kedi_pyodide__",
            "__builtins__": builtins.__dict__,
            "builtins": builtins,
            "typing": typing,
            "typing_extensions": typing_extensions,
            **{
                name: getattr(module, name)
                for module in (typing, typing_extensions)
                for name in module.__all__
                if not name.startswith("_") and hasattr(module, name)
            },
        },
    )
    installed = request.get("env", {})
    namespace.update({name: _from_json(value) for name, value in installed.items()})
    action = request["action"]
    code = request["code"]
    sync_names = request.get("syncNames", [])

    if action == "evaluate_inline":
        try:
            result = eval(compile(code, "<kedi-pyodide:inline>", "eval"), namespace, namespace)
        except SyntaxError:
            _run_block(namespace, code, sync_names)
            result = ""
    elif action == "execute_block":
        result = _run_block(namespace, code, sync_names)
    elif action == "execute_side_effects":
        exec(compile(code, "<kedi-pyodide:side-effects>", "exec"), namespace, namespace)
        result = None
    elif action == "execute_prelude":
        exec(compile(code, "<kedi-pyodide:prelude>", "exec"), namespace, namespace)
        result = None
    elif action == "evaluate_type_expression":
        value = eval(compile(code, "<kedi-pyodide:type>", "eval"), namespace, namespace)
        try:
            return {"ok": True, "result": _to_json(value), "env": {}}
        except TypeError:
            return {"ok": True, "type": _type_descriptor(value), "env": {}}
    elif action == "call_function":
        return _call_function(request, namespace)
    else:
        raise ValueError(f"Unknown notebook action: {action!r}")

    return {
        "ok": True,
        "result": _to_json(result),
        "env": _serializable_namespace(
            namespace, sync_names, installed if action in _CODE_ACTIONS else None
        ),
    }


def _handle_kedi_request(request):
    stdout = _KediOutput("stdout")
    stderr = _KediOutput("stderr")
    _CAPTURES.append((stdout, stderr))
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                response = _execute_kedi_request(request)
            except Exception as exc:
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


def _execute_kedi_json(request_json):
    return json.dumps(_handle_kedi_request(json.loads(request_json)))
`;

self.addEventListener("message", async (event) => {
  const { id, request } = event.data;
  activeRequestId = id;
  try {
    const pyodide = await pyodidePromise;
    if (request.action === "execute_terminal") {
      pyodide.globals.set(
        "__kedi_terminal_command_json",
        JSON.stringify(request.command),
      );
      const responseJson = await pyodide.runPythonAsync(TERMINAL_DRIVER);
      self.postMessage({ id, response: JSON.parse(responseJson) });
      return;
    }
    await ensureOptionalPackages(pyodide, request);
    pyodide.setStdin({ stdin: readStdin, isatty: true });
    pyodide.globals.set("__kedi_request_json", JSON.stringify(request));
    const responseJson = pyodide.runPython(
      "_execute_kedi_json(__kedi_request_json)",
    );
    self.postMessage({ id, response: JSON.parse(responseJson) });
  } catch (error) {
    self.postMessage({
      id,
      response: {
        ok: false,
        errorType: error?.name || "PyodideError",
        error: error?.message || String(error),
      },
    });
  } finally {
    activeRequestId = null;
  }
});
