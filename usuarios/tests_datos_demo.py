# -*- coding: utf-8 -*-
"""Pruebas del comando cargar_datos_demo (dos semanas de operación simulada para la sustentación).

La base se crea con cargar_datos_reales desde un JSON de prueba con los mismos nombres, stocks,
precios y recetas de los datos reales (sin teléfonos y con claves ficticias).
"""
import json
import tempfile
from datetime import date
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Sum
from django.test import TestCase
from django.utils import timezone

from activos.models import BajaActivo, MovimientoActivo
from distribucion.conciliacion import resumen_planilla
from distribucion.models import Averia, Cliente, Credito, Entrega, Planilla, PrecioPorCategoria
from produccion.models import CompraInsumo, ConsumoInsumo, Insumo, Produccion, Regalia
from reportes.detector import ejecutar_deteccion
from reportes.models import CierreAnual, Descuadre
from usuarios.management.commands.cargar_datos_demo import dias_habiles_previos
from usuarios.models import Usuario

DIA = date(2026, 11, 26)
HISTORIA = [date(2026, 11, d) for d in (12, 13, 14, 16, 17, 18, 19, 20, 21, 23, 24, 25)]

INSUMOS = {  # nombre: (categoría, unidad, stock_actual, stock_minimo)
    'Rollo de paca': ('Rollos', 'kilogramo', 13932, 26),
    'Bolsa 7 litros': ('Bolsas', 'unidad', 1000, 500),
    'Bolsa 7 litros tapa': ('Bolsas', 'unidad', 700, 500),
    'Botella 600 ml': ('Envases', 'unidad', 500, 300),
    'Termoencogible botellones': ('Sellos', 'unidad', 600, 300),
    'Rollo cinta fechado': ('Rollos', 'rollo', 10, 5),
    'Tapas botella 600 ml': ('Tapas', 'unidad', 500, 300),
    'Tapas botellones': ('Tapas', 'unidad', 500, 100),
    'Bolsa de reempaque para pacas': ('Bolsas', 'unidad', 0, 0),
}
PRODUCTOS = [  # nombre, presentación, contenido, unidad de contenido, unidades por empaque
    ('Bolsa 7 litros', 'BIN', 7, 'litro', 1),
    ('Bolsa 7 litros tapa', 'BIN', 7, 'litro', 1),
    ('Botellón 20 litros', 'BOT', 20, 'litro', 1),
    ('Paca bolsa 360 ml x 28 unidades', 'PAC', 360, 'mililitro', 28),
    ('Paca botella 600 ml x 12 unidades', 'PAC', 600, 'mililitro', 12),
    ('Hielo paca cubeta x 10 unidades', 'PAC', None, None, 10),
    ('Refresco paca x 30 unidades', 'PAC', None, None, 30),
]
PRECIOS = {  # producto: (REG, MAY)
    'Bolsa 7 litros': (1900, 1600),
    'Bolsa 7 litros tapa': (2200, 2000),
    'Botellón 20 litros': (8000, 7000),
    'Paca bolsa 360 ml x 28 unidades': (4500, 4000),
    'Paca botella 600 ml x 12 unidades': (6000, 5400),
    'Hielo paca cubeta x 10 unidades': (5000, 4500),
    'Refresco paca x 30 unidades': (5000, 4500),
}
RECETAS = [
    ('Bolsa 7 litros', 'Bolsa 7 litros', 1),
    ('Bolsa 7 litros tapa', 'Bolsa 7 litros tapa', 1),
    ('Botellón 20 litros', 'Termoencogible botellones', 1),
    ('Botellón 20 litros', 'Tapas botellones', 1),
    ('Paca botella 600 ml x 12 unidades', 'Botella 600 ml', 12),
    ('Paca botella 600 ml x 12 unidades', 'Tapas botella 600 ml', 12),
    ('Paca botella 600 ml x 12 unidades', 'Bolsa de reempaque para pacas', 1),
    ('Paca bolsa 360 ml x 28 unidades', 'Bolsa de reempaque para pacas', 1),
]
BASE = {
    'categorias': [{'nombre': n} for n in ('Bolsas', 'Envases', 'Rollos', 'Tapas', 'Sellos')],
    'unidades': [{'nombre': n} for n in ('unidad', 'kilogramo', 'litro', 'mililitro', 'rollo')],
    'insumos': [{'nombre': n, 'categoria': c, 'unidad': u, 'stock_actual': s, 'stock_minimo': m}
                for n, (c, u, s, m) in INSUMOS.items()],
    'productos': [{'nombre': n, 'presentacion': p, 'contenido_cantidad': c, 'contenido_unidad': cu,
                   'unidades_por_empaque': e, 'unidad_medida': 'unidad'} for n, p, c, cu, e in PRODUCTOS],
    'precios': [{'producto': p, 'categoria': cat, 'precio': precio}
                for p, (reg, may) in PRECIOS.items() for cat, precio in (('REG', reg), ('MAY', may))],
    'recetas': [{'producto': p, 'insumo': i, 'cantidad_por_unidad': c} for p, i, c in RECETAS],
    'clientes': [{'nombre': n, 'categoria': c, 'autoriza_datos': False} for n, c in (
        ('Colegio Esmeralda', 'MAY'), ('Yeison Esmeralda', 'REG'),
        ('Arenera Variante', 'REG'), ('Hielo Sumapaz', 'MAY'))],
    'usuarios': [{'username': u, 'first_name': f, 'last_name': l, 'rol': r, 'password': 'clave-ficticia-1'}
                 for u, f, l, r in (('ecervera', 'Edwin', 'Cervera', 'ADMIN'),
                                    ('wcervera', 'Wilson', 'Cervera', 'PROD'),
                                    ('nvillanueva', 'Nicolás', 'Villanueva', 'DIST'),
                                    ('sebastian', 'Sebastián', '', 'DIST'),
                                    ('cespana', 'Camilo', 'España', 'DIST'))],
    'activos': [{'tipo': 'BOT', 'fecha': '2026-09-18', 'momento': 'INI', 'lleno': 3, 'vacio': 8, 'clientes': 3},
                {'tipo': 'CAN', 'fecha': '2026-09-18', 'momento': 'INI', 'lleno': 52, 'vacio': 34, 'clientes': 50}],
}


def cargar_base():
    with tempfile.TemporaryDirectory() as tmp:
        ruta = Path(tmp) / 'base.json'
        ruta.write_text(json.dumps(BASE), encoding='utf-8')
        call_command('cargar_datos_reales', archivo=str(ruta), stdout=StringIO())


def cargar_demo(dia='2026-11-26', **opciones):
    salida = StringIO()
    call_command('cargar_datos_demo', dia=dia, stdout=salida, **opciones)
    return salida.getvalue()


def clientes_demo():
    return Cliente.objects.filter(nombre__endswith='(demo)')


class DiasHabilesTests(TestCase):
    def test_doce_dias_lunes_a_sabado_antes_del_dia(self):
        self.assertEqual(dias_habiles_previos(DIA), HISTORIA)

    def test_dia_en_domingo_termina_el_sabado_anterior(self):
        dias = dias_habiles_previos(date(2026, 11, 29))
        self.assertEqual(len(dias), 12)
        self.assertEqual(dias[-1], date(2026, 11, 28))
        self.assertFalse([d for d in dias if d.weekday() == 6])


class EscenarioDemoTests(TestCase):
    """Escenario completo cargado una vez; las pruebas solo leen (salvo la detección, que se revierte)."""

    @classmethod
    def setUpTestData(cls):
        cargar_base()
        cls.salida = cargar_demo()

    def test_carga_el_escenario(self):
        self.assertEqual(clientes_demo().count(), 4)
        self.assertFalse(clientes_demo().filter(autoriza_datos=False).exists())
        self.assertFalse(clientes_demo().exclude(telefono='').exists())
        self.assertEqual(CompraInsumo.objects.filter(factura__startswith='DEMO-').count(), 2)
        self.assertEqual(Produccion.objects.filter(lote__startswith='DEMO-').count(), 12)
        self.assertFalse(Produccion.objects.exclude(registrado_por__username='wcervera').exists())
        self.assertEqual(Planilla.objects.count(), 18)
        self.assertEqual(Planilla.objects.filter(distribuidor__username='nvillanueva').count(), 12)
        self.assertEqual(Planilla.objects.filter(distribuidor__username='cespana').count(), 6)
        self.assertEqual(Planilla.objects.filter(estado=Planilla.Estado.VALIDADA).count(), 17)
        pendiente = Planilla.objects.get(estado=Planilla.Estado.PENDIENTE_VALIDACION)
        self.assertEqual((pendiente.distribuidor.username, pendiente.fecha), ('nvillanueva', HISTORIA[-1]))
        self.assertTrue(80 <= Entrega.objects.count() <= 100, Entrega.objects.count())
        self.assertEqual(Credito.objects.count(),
                         Entrega.objects.filter(modalidad_pago=Entrega.ModalidadPago.CREDITO).count())
        self.assertTrue(6 <= Credito.objects.count() <= 10, Credito.objects.count())
        self.assertEqual(Averia.objects.count(), 3)
        self.assertIsNotNone(Regalia.objects.get().produccion)
        self.assertEqual(MovimientoActivo.objects.filter(fecha__in=HISTORIA).count(), 48)
        self.assertEqual(BajaActivo.objects.count(), 1)
        descuadre = Descuadre.objects.get()
        self.assertTrue(descuadre.resuelto)
        self.assertFalse(descuadre.es_automatico)

    def test_fechas_de_la_historia(self):
        fechas = set(Produccion.objects.values_list('fecha', flat=True))
        fechas |= set(CompraInsumo.objects.values_list('fecha', flat=True))
        fechas |= set(Planilla.objects.values_list('fecha', flat=True))
        fechas |= set(Regalia.objects.values_list('fecha', flat=True))
        self.assertTrue(fechas <= set(HISTORIA), fechas - set(HISTORIA))
        for registro in list(Planilla.objects.all()) + list(Produccion.objects.all()):
            self.assertEqual(timezone.localtime(registro.creado_en).date(), registro.fecha)

    def test_precio_de_cada_entrega_es_el_de_su_categoria(self):
        for entrega in Entrega.objects.select_related('cliente', 'producto'):
            precio = PrecioPorCategoria.objects.get(categoria=entrega.cliente.categoria, producto=entrega.producto)
            self.assertEqual(entrega.precio_unitario, precio.precio, entrega)

    def test_stock_de_insumos_cuadra_y_deja_dos_alertas(self):
        for insumo in Insumo.objects.all():
            compras = insumo.compras.aggregate(t=Sum('cantidad'))['t'] or 0
            consumos = ConsumoInsumo.objects.filter(insumo=insumo).aggregate(t=Sum('cantidad'))['t'] or 0
            self.assertEqual(insumo.stock_actual, INSUMOS[insumo.nombre][2] + compras - consumos, insumo.nombre)
            self.assertGreaterEqual(insumo.stock_actual, 0, insumo.nombre)
        alertas = {i.nombre for i in Insumo.objects.all() if i.alerta_stock}
        self.assertEqual(alertas, {'Botella 600 ml', 'Tapas botella 600 ml'})

    def test_conciliacion_cuadra_salvo_un_faltante(self):
        pendiente = Planilla.objects.get(estado=Planilla.Estado.PENDIENTE_VALIDACION)
        for planilla in Planilla.objects.all():
            for fila in resumen_planilla(planilla):
                esperado = 1 if (planilla == pendiente and fila['producto'].nombre.startswith('Paca bolsa 360')) else 0
                self.assertEqual(fila['diferencia'], esperado, (planilla, fila['producto']))

    def test_activos_conservan_totales_y_encadenan_dias(self):
        dia_baja = BajaActivo.objects.get().movimiento
        self.assertEqual((dia_baja.fecha, dia_baja.momento, dia_baja.tipo_activo), (HISTORIA[7], 'FIN', 'BOT'))
        for tipo, total, inicial in (('BOT', 14, (3, 8, 3)), ('CAN', 136, (52, 34, 50))):
            anterior = None
            for fecha in HISTORIA:
                ini = MovimientoActivo.objects.get(fecha=fecha, momento='INI', tipo_activo=tipo)
                fin = MovimientoActivo.objects.get(fecha=fecha, momento='FIN', tipo_activo=tipo)
                conteo_ini = (ini.cantidad_en_planta_lleno, ini.cantidad_en_planta_vacio, ini.cantidad_en_clientes)
                if anterior is None:
                    self.assertEqual(conteo_ini, inicial)
                else:
                    self.assertEqual(conteo_ini + (ini.cantidad_baja,), anterior)
                self.assertEqual((ini.total, fin.total), (total, total), (tipo, fecha))
                baja_esperada = 1 if (tipo == 'BOT' and fecha >= HISTORIA[7]) else 0
                self.assertEqual(fin.cantidad_baja, baja_esperada, (tipo, fecha))
                if tipo == 'CAN':  # como en MovimientoActivoForm: «vacías» no aplica a canastillas
                    self.assertEqual(fin.cantidad_en_planta_vacio, 0, fecha)
                anterior = (fin.cantidad_en_planta_lleno, fin.cantidad_en_planta_vacio,
                            fin.cantidad_en_clientes, fin.cantidad_baja)

    def test_creditos_fechados_y_con_estados_de_pago(self):
        pagados = abonos = pendientes = 0
        for credito in Credito.objects.select_related('entrega__planilla'):
            self.assertEqual(credito.monto, credito.entrega.subtotal)
            self.assertEqual(credito.fecha_creacion, credito.entrega.planilla.fecha)
            if credito.pagado:
                pagados += 1
                self.assertEqual(credito.saldo_pendiente, 0)
                self.assertGreaterEqual(credito.fecha_pago, credito.fecha_creacion)
                self.assertLess(credito.fecha_pago, DIA)
            elif credito.saldo_pendiente < credito.monto:
                abonos += 1
                self.assertGreater(credito.saldo_pendiente, 0)
            else:
                pendientes += 1
        self.assertTrue(pagados and abonos and pendientes, (pagados, abonos, pendientes))
        pendiente = Planilla.objects.get(estado=Planilla.Estado.PENDIENTE_VALIDACION)
        self.assertTrue(Credito.objects.filter(entrega__planilla=pendiente, pagado=False).exists())

    def test_deteccion_encuentra_lo_planeado(self):
        admin = Usuario.objects.get(username='ecervera')
        creados = ejecutar_deteccion(date(2026, 11, 1), HISTORIA[-1], admin)
        hallazgos = {(d.descripcion.split(':')[0], d.tipo, d.severidad) for d in creados}
        self.assertEqual(hallazgos, {
            ('Refresco paca x 30 unidades', 'PV', 'CRI'),
            ('Refresco paca x 30 unidades', 'VI', 'CRI'),
            ('Paca bolsa 360 ml x 28 unidades', 'PV', 'MOD'),
            ('Botellón 20 litros', 'PV', 'LEV'),
        })

    def test_deteccion_despues_de_los_pasos_en_vivo_de_la_guia(self):
        """Pasos en vivo de la guía: Wilson produce 10 botellones y Nicolás entrega 3+1 botellones y 2+2
        pacas 360. La detección debe seguir mostrando las tres severidades."""
        from produccion.models import Producto
        bot = Producto.objects.get(nombre='Botellón 20 litros')
        p360 = Producto.objects.get(nombre='Paca bolsa 360 ml x 28 unidades')
        Produccion.objects.create(fecha=DIA, lote='PROD-20261126-001', producto=bot, cantidad_producida=10,
                                  registrado_por=Usuario.objects.get(username='wcervera'))
        planilla = Planilla.objects.create(fecha=DIA, distribuidor=Usuario.objects.get(username='nvillanueva'),
                                           estado=Planilla.Estado.VALIDADA)
        for cliente, producto, cantidad, precio in (('Colegio Esmeralda', bot, 3, 7000),
                                                    ('Colegio Esmeralda', p360, 2, 4000),
                                                    ('Tienda Doña Rosa (demo)', p360, 2, 4500),
                                                    ('Yeison Esmeralda', bot, 1, 8000)):
            Entrega.objects.create(planilla=planilla, cliente=Cliente.objects.get(nombre=cliente), producto=producto,
                                   cantidad=cantidad, precio_unitario=precio, modalidad_pago='EFE')
        creados = ejecutar_deteccion(date(2026, 11, 1), DIA, Usuario.objects.get(username='ecervera'))
        hallazgos = {(d.descripcion.split(':')[0], d.tipo, d.severidad) for d in creados}
        self.assertEqual(hallazgos, {
            ('Refresco paca x 30 unidades', 'PV', 'CRI'),
            ('Refresco paca x 30 unidades', 'VI', 'CRI'),
            ('Paca bolsa 360 ml x 28 unidades', 'PV', 'MOD'),
            ('Botellón 20 litros', 'PV', 'LEV'),
        })

    def test_resumen_trae_las_cifras_para_la_guia(self):
        self.assertIn('ventas validadas del mes', self.salida)
        self.assertIn('Botella 600 ml', self.salida)


class ProteccionesDemoTests(TestCase):
    def test_exige_datos_reales(self):
        with self.assertRaises(CommandError) as ctx:
            cargar_demo()
        self.assertIn('Botellón 20 litros', str(ctx.exception))
        self.assertFalse(Cliente.objects.exists())

    def test_no_carga_dos_veces(self):
        cargar_base()
        cargar_demo()
        with self.assertRaises(CommandError):
            cargar_demo()
        self.assertEqual(Planilla.objects.count(), 18)

    def test_dry_run_no_guarda_nada(self):
        cargar_base()
        salida = cargar_demo(dry_run=True)
        self.assertIn('DRY-RUN', salida)
        self.assertFalse(Planilla.objects.exists())
        self.assertFalse(clientes_demo().exists())
        self.assertEqual(Insumo.objects.get(nombre='Botella 600 ml').stock_actual, 500)

    def test_anio_cerrado_falla(self):
        cargar_base()
        CierreAnual.objects.create(anio=2026, cerrado_por=Usuario.objects.get(username='ecervera'))
        with self.assertRaises(CommandError):
            cargar_demo()
        self.assertFalse(clientes_demo().exists())

    def test_conteo_existente_en_la_historia_falla(self):
        cargar_base()
        MovimientoActivo.objects.create(
            fecha=HISTORIA[3], momento='INI', tipo_activo='BOT', cantidad_en_planta_lleno=3,
            cantidad_en_planta_vacio=8, cantidad_en_clientes=3,
            registrado_por=Usuario.objects.get(username='wcervera'))
        with self.assertRaises(CommandError) as ctx:
            cargar_demo()
        self.assertIn('conteo', str(ctx.exception).lower())
        self.assertFalse(clientes_demo().exists())

    def test_avisa_movimientos_previos(self):
        from produccion.models import Producto
        cargar_base()
        Produccion.objects.create(
            fecha=date(2026, 11, 3), lote='L-REAL-1', producto=Producto.objects.get(nombre='Botellón 20 litros'),
            cantidad_producida=5, registrado_por=Usuario.objects.get(username='wcervera'))
        salida = cargar_demo()
        self.assertIn('ya tenía movimientos', salida)
        self.assertEqual(Planilla.objects.count(), 18)
