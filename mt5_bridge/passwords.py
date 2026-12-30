"""Reglas de contrasena para cuentas MT5.

La contrasena la elige el cliente. Money Broker NUNCA la guarda, la registra
ni la envia por correo: solo la pasa al servidor MT5 en el momento de crear
la cuenta o de restablecerla. Estas reglas son conservadoras; el servidor MT5
real aplica las suyas y puede rechazar mas.
"""
from __future__ import annotations

from .contracts import Mt5InvalidRequest

MIN_LEN = 8
MAX_LEN = 16
MIN_CLASSES = 3  # de: mayuscula, minuscula, digito, simbolo


def validate_password(password: str) -> None:
    if not isinstance(password, str) or not (MIN_LEN <= len(password) <= MAX_LEN):
        raise Mt5InvalidRequest(f"La contraseña debe tener entre {MIN_LEN} y {MAX_LEN} caracteres.")
    if any(ch.isspace() for ch in password):
        raise Mt5InvalidRequest("La contraseña no puede tener espacios.")
    classes = sum([
        any(c.isupper() for c in password),
        any(c.islower() for c in password),
        any(c.isdigit() for c in password),
        any(not c.isalnum() for c in password),
    ])
    if classes < MIN_CLASSES:
        raise Mt5InvalidRequest(
            "Usa al menos 3 tipos: mayúscula, minúscula, número y símbolo.")
