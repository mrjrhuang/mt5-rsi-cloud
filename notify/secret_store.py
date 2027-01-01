"""本地密钥存储：保存 SMTP 授权码等敏感信息。

存储策略（按优先级）：
1. 用户级环境变量（HKCU\\Environment），与原操作说明一致，手工设置也能生效；
2. Windows DPAPI 加密文件 %APPDATA%\\MT5Dashboard\\secrets.json，仅当前 Windows
   用户可解密，重启程序/重启电脑后仍然有效，不把明文写进项目目录。

面板保存授权码时两处同时写入并广播环境变量变更，因此保存后无需重启即可测试。
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
from typing import Dict, Optional, Tuple

try:
    import winreg  # type: ignore  # 仅 Windows 可用
except ImportError:  # 非 Windows 环境仅读环境变量
    winreg = None


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _win32_crypt(data: bytes, protect: bool) -> Optional[bytes]:
    """调用 Windows DPAPI 加/解密数据；失败返回 None。"""
    if sys.platform != "win32" or not data:
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        buf = ctypes.create_string_buffer(data, len(data))
        in_blob = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        out_blob = _DataBlob()
        func = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
        if protect:
            func.argtypes = [
                ctypes.POINTER(_DataBlob), ctypes.c_wchar_p, ctypes.c_void_p,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DataBlob),
            ]
            ok = func(ctypes.byref(in_blob), "MT5Dashboard", None, None, None, 0, ctypes.byref(out_blob))
        else:
            func.argtypes = [
                ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DataBlob),
            ]
            ok = func(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
        if not ok:
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))
    except Exception:
        return None


def _secret_file() -> str:
    """DPAPI 密钥文件的固定路径（%APPDATA%\\MT5Dashboard\\secrets.json）。"""
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "MT5Dashboard", "secrets.json")


def _load_store() -> Dict[str, str]:
    path = _secret_file()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_store(store: Dict[str, str]) -> Tuple[bool, str]:
    path = _secret_file()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True, ""
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def save_secret(env_name: str, value: str) -> Tuple[bool, str]:
    """保存密钥：写 DPAPI 文件 + 用户级环境变量，并广播环境变更。

    返回 (是否成功, 错误说明)；任一处成功即视为成功（提示仍可用）。
    """
    errors = []
    file_ok = False
    encrypted = _win32_crypt(value.encode("utf-8"), True)
    if encrypted is not None:
        store = _load_store()
        store[env_name] = base64.b64encode(encrypted).decode("ascii")
        file_ok, err = _write_store(store)
        if not file_ok:
            errors.append(f"密钥文件写入失败：{err}")
    else:
        errors.append("DPAPI 加密不可用")

    env_ok = False
    if winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, env_name, 0, winreg.REG_SZ, value)
            try:
                ctypes.windll.user32.SendMessageTimeoutW(
                    0xFFFF, 0x001A, 0, ctypes.c_wchar_p("Environment"), 0x0002, 1000, None
                )
            except Exception:
                pass
            env_ok = True
        except Exception as exc:
            errors.append(f"环境变量写入失败：{type(exc).__name__}: {exc}")
    os.environ[env_name] = value
    if file_ok or env_ok:
        return True, ""
    return False, "；".join(errors) or "保存失败"


def load_secret(env_name: str) -> str:
    """读取密钥：优先用户级环境变量，其次 DPAPI 加密文件；没有时返回空串。"""
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    token = _load_store().get(env_name)
    if not token:
        return ""
    try:
        raw = base64.b64decode(token.encode("ascii"))
        plain = _win32_crypt(raw, False)
        if plain:
            return plain.decode("utf-8").strip()
    except Exception:
        pass
    return ""


def has_secret(env_name: str) -> bool:
    """是否已保存过该密钥。"""
    return bool(load_secret(env_name))
