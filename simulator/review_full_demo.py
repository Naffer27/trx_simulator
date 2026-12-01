"""Fictional examples kept in code, never customer records or database fixtures."""
from copy import deepcopy

CLIENTS = [
    {'code': 'demo-01', 'name': 'Cliente de demostración A', 'stage': 'Activo',
     'kyc': 'Aprobado', 'source': 'IB de demostración', 'account': 'Cuenta de ejemplo A',
     'product': 'STANDARD', 'balance': '1,250.00', 'equity': '1,238.50', 'lots': '0.20',
     'class': 'Normal', 'support': 'Consulta resuelta',
     'timeline': ['Registro completado', 'KYC aprobado', 'Depósito acreditado', 'Cuenta activa']},
    {'code': 'demo-02', 'name': 'Cliente de demostración B', 'stage': 'Verificación',
     'kyc': 'Pendiente', 'source': 'Sin atribución', 'account': 'Cuenta de ejemplo B',
     'product': 'DEMO', 'balance': '10,000.00', 'equity': '10,000.00', 'lots': '0.00',
     'class': 'Sin evaluación', 'support': 'Consulta pendiente',
     'timeline': ['Registro completado', 'Documentación enviada', 'Revisión pendiente']},
    {'code': 'demo-03', 'name': 'Cliente de demostración C', 'stage': 'Registrado',
     'kyc': 'Sin enviar', 'source': 'IB de demostración', 'account': 'Sin cuenta',
     'product': '—', 'balance': '—', 'equity': '—', 'lots': '0.00',
     'class': 'Sin evaluación', 'support': 'Sin consultas',
     'timeline': ['Registro completado', 'Verificación pendiente']},
]

SECTIONS = [
    ('clients', 'Clientes'), ('accounts', 'Cuentas y actividad'), ('kyc', 'Verificación KYC'),
    ('support', 'Soporte'), ('ib', 'Afiliados e IB'), ('catalog', 'Productos y mercados'),
]

TABLES = {
    'accounts': {'title': 'Cuentas y actividad de ejemplo',
        'headers': ['Cuenta', 'Cliente', 'Producto', 'Balance USD', 'Equity USD', 'Lotes'],
        'rows': [[c['account'], c['name'], c['product'], c['balance'], c['equity'], c['lots']] for c in CLIENTS[:2]]},
    'kyc': {'title': 'Cola de verificación de ejemplo',
        'headers': ['Cliente', 'Estado', 'Documentación', 'Siguiente etapa'],
        'rows': [[CLIENTS[0]['name'], 'Aprobado', 'Documento de ejemplo · sin archivo', 'Proceso completado'],
                 [CLIENTS[1]['name'], 'Pendiente', 'Documento de ejemplo · sin archivo', 'Revisión del equipo'],
                 [CLIENTS[2]['name'], 'Sin enviar', 'Sin documentos', 'Esperar envío']]},
    'support': {'title': 'Bandeja de soporte de ejemplo',
        'headers': ['Caso', 'Cliente', 'Categoría', 'Estado', 'Prioridad'],
        'rows': [['Caso DEMO-A', CLIENTS[0]['name'], 'Cuenta', 'Resuelto', 'Normal'],
                 ['Caso DEMO-B', CLIENTS[1]['name'], 'Verificación', 'Pendiente', 'Normal']]},
    'ib': {'title': 'Red de afiliados de ejemplo',
        'headers': ['Afiliado', 'Relación', 'Tarifa ilustrativa USD/lote', 'Estado'],
        'rows': [['IB de demostración', 'Directo', '5.00', 'Habilitado'],
                 ['Sub-IB de demostración', 'Debajo del IB de demostración', '3.00', 'Habilitado']]},
    'catalog': {'title': 'Catálogo de ejemplo',
        'headers': ['Elemento', 'Tipo', 'Propósito'],
        'rows': [['STANDARD', 'Cuenta', 'Operación con cuenta real'], ['DEMO', 'Cuenta', 'Práctica con saldo simulado'],
                 ['CHALLENGE', 'Cuenta', 'Evaluación'], ['EURUSD', 'Instrumento', 'Par de divisas'],
                 ['BTCUSD', 'Instrumento', 'Criptoactivo']]},
}


def demo_crm(section='clients', client_code=None):
    if section not in dict(SECTIONS):
        raise ValueError('Sección no válida.')
    client = next((c for c in CLIENTS if c['code'] == client_code), None)
    if client_code and client is None:
        raise ValueError('Ficha de demostración no encontrada.')
    return deepcopy({'section': section, 'section_title': dict(SECTIONS)[section],
                     'sections': SECTIONS, 'clients': CLIENTS, 'client': client,
                     'table': TABLES.get(section)})


def demo_metric_details():
    return {
        'sources': [
            ['Fuente de ejemplo A', '80', '24', '30.0%', '$200.00', '$18.00', '60%'],
            ['Fuente de ejemplo B', '40', '8', '20.0%', '$150.00', '$12.00', '50%'],
        ],
        'cohorts': [['Cohorte de ejemplo A', '100%', '75%', '60%', '50%'],
                    ['Cohorte de ejemplo B', '100%', '65%', '—', '—']],
    }
