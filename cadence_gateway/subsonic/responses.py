"""OpenSubsonic JSON, JSONP, and XML response builders."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from typing import Any

from fastapi import Response

from cadence_gateway import APP_TYPE, OPENSUBSONIC_VERSION, __version__

SUBSONIC_XML_NS = "http://subsonic.org/restapi"

_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "*",
}


def build_envelope(
    payload: dict[str, Any] | None = None,
    *,
    status: str = "ok",
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a standard OpenSubsonic subsonic-response dictionary."""
    inner: dict[str, Any] = {
        "status": status,
        "version": OPENSUBSONIC_VERSION,
        "type": APP_TYPE,
        "serverVersion": __version__,
        "openSubsonic": True,
    }
    if error is not None:
        inner["error"] = error
    elif payload:
        inner.update(payload)
    return {"subsonic-response": inner}


def _append_xml_value(parent: ET.Element, key: str, value: Any) -> None:
    if value is None:
        return
    if isinstance(value, dict):
        child = ET.SubElement(parent, key)
        for sub_k, sub_v in value.items():
            if isinstance(sub_v, (dict, list)):
                _append_xml_value(child, sub_k, sub_v)
            elif sub_v is not None:
                child.set(sub_k, _to_xml_scalar(sub_v))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                _append_xml_value(parent, key, item)
            elif item is not None:
                child = ET.SubElement(parent, key)
                child.text = _to_xml_scalar(item)
    else:
        parent.set(key, _to_xml_scalar(value))


def _to_xml_scalar(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def envelope_to_xml(envelope: dict[str, Any]) -> bytes:
    """Serialize a subsonic-response dict into Subsonic XML."""
    inner = envelope["subsonic-response"]
    root = ET.Element("subsonic-response", {"xmlns": SUBSONIC_XML_NS})
    for key, val in inner.items():
        if isinstance(val, (dict, list)):
            _append_xml_value(root, key, val)
        elif val is not None:
            root.set(key, _to_xml_scalar(val))
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def subsonic_response(
    payload: dict[str, Any] | None = None,
    *,
    fmt: str | None = "json",
    callback: str | None = None,
    status: str = "ok",
    error: dict[str, Any] | None = None,
    status_code: int = 200,
) -> Response:
    """Serialize an OpenSubsonic payload according to requested f=json|jsonp|xml format."""
    envelope = build_envelope(payload, status=status, error=error)
    fmt_norm = (fmt or "xml").strip().lower()

    if fmt_norm == "xml":
        return Response(
            content=envelope_to_xml(envelope),
            status_code=status_code,
            media_type="application/xml; charset=utf-8",
            headers=_CORS_HEADERS,
        )

    body = json.dumps(envelope, ensure_ascii=False)
    if fmt_norm == "jsonp" and callback:
        safe_cb = "".join(ch for ch in callback if ch.isalnum() or ch in ("_", ".")) or "callback"
        return Response(
            content=f"{safe_cb}({body});",
            status_code=status_code,
            media_type="application/javascript; charset=utf-8",
            headers=_CORS_HEADERS,
        )

    return Response(
        content=body,
        status_code=status_code,
        media_type="application/json; charset=utf-8",
        headers=_CORS_HEADERS,
    )


def rewrite_identity_in_response(
    raw_body: bytes,
    *,
    fmt: str | None = "json",
    callback: str | None = None,
    status_code: int = 200,
) -> Response | None:
    """Rewrite upstream Navidrome ping envelope type/serverVersion to Cadence identity."""
    fmt_norm = (fmt or "xml").strip().lower()
    if fmt_norm in ("json", "jsonp"):
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        inner = parsed.get("subsonic-response")
        if not isinstance(inner, dict):
            return None
        inner["type"] = APP_TYPE
        inner["serverVersion"] = __version__
        inner["openSubsonic"] = True
        inner.setdefault("version", OPENSUBSONIC_VERSION)
        body = json.dumps(parsed, ensure_ascii=False)
        if fmt_norm == "jsonp" and callback:
            safe_cb = "".join(ch for ch in callback if ch.isalnum() or ch in ("_", ".")) or "callback"
            return Response(
                content=f"{safe_cb}({body});",
                status_code=status_code,
                media_type="application/javascript; charset=utf-8",
                headers=_CORS_HEADERS,
            )
        return Response(
            content=body,
            status_code=status_code,
            media_type="application/json; charset=utf-8",
            headers=_CORS_HEADERS,
        )

    try:
        root = ET.fromstring(raw_body)
    except ET.ParseError:
        return None
    root.set("type", APP_TYPE)
    root.set("serverVersion", __version__)
    root.set("openSubsonic", "true")
    if "version" not in root.attrib:
        root.set("version", OPENSUBSONIC_VERSION)
    ET.register_namespace("", SUBSONIC_XML_NS)
    return Response(
        content=ET.tostring(root, encoding="utf-8", xml_declaration=True),
        status_code=status_code,
        media_type="application/xml; charset=utf-8",
        headers=_CORS_HEADERS,
    )
