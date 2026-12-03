"""Names a rule can read without declaring them on every JavaScript engine
the field app runs on: the ECMAScript standard globals and the globals React
Native and its engines (Hermes, JavaScriptCore) define.

The lists err on the side of including a name: one missing here would block
a rule that works, while an extra one only leaves an undeclared name
unreported. Globals the field app sets itself (`global.x = …`) are read
from avni-client by `avni-rules-kb sync` into the class member list.
"""

from __future__ import annotations

ECMASCRIPT_GLOBALS: frozenset[str] = frozenset({
    "globalThis", "Infinity", "NaN", "undefined", "arguments",
    "eval", "isFinite", "isNaN", "parseFloat", "parseInt",
    "decodeURI", "decodeURIComponent", "encodeURI", "encodeURIComponent", "escape", "unescape",
    "Object", "Function", "Boolean", "Symbol", "Number", "BigInt", "Math", "Date", "String", "RegExp", "JSON",
    "Error", "AggregateError", "EvalError", "RangeError", "ReferenceError", "SyntaxError", "TypeError", "URIError",
    "Array", "Int8Array", "Uint8Array", "Uint8ClampedArray", "Int16Array", "Uint16Array", "Int32Array",
    "Uint32Array", "Float32Array", "Float64Array", "BigInt64Array", "BigUint64Array",
    "Map", "Set", "WeakMap", "WeakSet", "WeakRef", "FinalizationRegistry",
    "ArrayBuffer", "SharedArrayBuffer", "DataView", "Atomics", "Promise", "Proxy", "Reflect", "Intl",
})

PLATFORM_GLOBALS: frozenset[str] = frozenset({
    "global", "window", "self", "console", "print", "HermesInternal", "__DEV__", "process", "require",
    "setTimeout", "clearTimeout", "setInterval", "clearInterval", "setImmediate", "clearImmediate",
    "queueMicrotask", "requestAnimationFrame", "cancelAnimationFrame", "requestIdleCallback",
    "cancelIdleCallback", "fetch", "Headers", "Request", "Response", "FormData", "XMLHttpRequest", "WebSocket",
    "Blob", "File", "FileReader", "URL", "URLSearchParams", "AbortController", "AbortSignal", "Event",
    "EventTarget", "DOMException", "TextEncoder", "TextDecoder", "atob", "btoa", "structuredClone", "alert",
    "navigator", "performance", "crypto", "nativeFabricUIManager", "nativeModuleProxy",
})
