# -*- coding: utf-8 -*-
"""
Comando: python manage.py cargar_datos_demo --dia AAAA-MM-DD [--dry-run]

Agrega DOS SEMANAS de operación simulada encima de los datos reales que dejó
cargar_datos_reales, para la demostración ante el jurado. --dia es el día de la
demostración: la historia son los 12 días hábiles (lunes a sábado) anteriores, así el
tablero del ADMIN (mes en curso) sale con datos y nada queda con la fecha del día.

Qué crea (determinista, sin azar: la misma base da siempre los mismos números):
  - 4 clientes «(demo)» (1 mayorista y 3 regulares), sin teléfono y con autorización de datos.
  - 2 compras de insumos (factura DEMO-00N) y 12 lotes (DEMO-MMDD-COD) con el consumo de
    insumos según la receta: el stock sube y baja igual que en las pantallas.
  - 18 planillas (Nicolás los 12 días; Camilo lunes, miércoles y viernes) con cargue,
    entregas al precio de la categoría del cliente, averías, devolución y créditos.
  - Conteo de inicio y fin de jornada de botellones y canastillas cada día, con una baja.
  - 1 regalía y 1 descuadre manual ya resuelto.

Deja listo para mostrar en vivo: la planilla de Nicolás del último día por validar (con 1
faltante en la conciliación), 2 insumos bajo el mínimo y diferencias entre producción y
ventas que «Detectar descuadres» encuentra (Refresco crítico, Paca 360 moderado, Botellón leve).

No carga dos veces. Para quitarlo, se restaura el backup tomado justo antes de cargarlo
(ver sustentacion/GUIA_DEMO_SUSTENTACION.md):

    docker compose exec web python manage.py backup_bd
    docker compose exec web python manage.py cargar_datos_demo --dia 2026-11-26 --dry-run
    docker compose exec web python manage.py cargar_datos_demo --dia 2026-11-26
"""
import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from activos.models import BajaActivo, MovimientoActivo
from distribucion.conciliacion import disponible_en_planta
from distribucion.models import (
    Averia, CargaRuta, Cliente, Credito, Entrega, Planilla, PrecioPorCategoria,
)
from produccion.models import (
    CompraInsumo, ConsumoInsumo, Insumo, Produccion, Producto, RecetaProducto, Regalia,
)
from reportes.cierres import anio_cerrado
from reportes.models import Descuadre
from usuarios.models import Usuario

DIAS_HISTORIA = 12
MARCA = 'de demostración (sustentación)'

PRODUCTOS = {
    'BOT': 'Botellón 20 litros',
    'P360': 'Paca bolsa 360 ml x 28 unidades',
    'P600': 'Paca botella 600 ml x 12 unidades',
    'B7L': 'Bolsa 7 litros',
    'B7T': 'Bolsa 7 litros tapa',
    'HIE': 'Hielo paca cubeta x 10 unidades',
    'REF': 'Refresco paca x 30 unidades',
}
CLIENTES_REALES = ['Colegio Esmeralda', 'Yeison Esmeralda', 'Arenera Variante', 'Hielo Sumapaz']
CLIENTES_DEMO = [  # nombre, categoría, dirección
    ('Restaurante El Fogón (demo)', 'MAY', 'Barrio Centro, Melgar'),
    ('Tienda Doña Rosa (demo)', 'REG', 'Barrio La Florida, Melgar'),
    ('Panadería La Espiga (demo)', 'REG', 'Carrera 25, Melgar'),
    ('Minimercado El Paso (demo)', 'REG', 'Vía a Girardot, Melgar'),
]
USUARIOS = {  # clave interna: (username, rol)
    'admin': ('ecervera', 'ADMIN'),
    'prod': ('wcervera', 'PROD'),
    'nicolas': ('nvillanueva', 'DIST'),
    'camilo': ('cespana', 'DIST'),
}
# (distribuidor, días de la semana que trabaja, visitas por planilla, clientes en rotación)
RUTAS = [
    ('nicolas', {0, 1, 2, 3, 4, 5}, 3, ['Yeison Esmeralda', 'Tienda Doña Rosa (demo)',
                                         'Panadería La Espiga (demo)', 'Minimercado El Paso (demo)',
                                         'Colegio Esmeralda']),
    ('camilo', {0, 2, 4}, 2, ['Colegio Esmeralda', 'Arenera Variante', 'Hielo Sumapaz',
                              'Restaurante El Fogón (demo)']),
]
CANASTAS = {  # lo que compra cada cliente en una visita: (producto, cantidad)
    'Colegio Esmeralda': [('BOT', 4), ('P360', 6)],
    'Yeison Esmeralda': [('BOT', 1)],
    'Arenera Variante': [('BOT', 3), ('P600', 2)],
    'Hielo Sumapaz': [('B7L', 8)],
    'Restaurante El Fogón (demo)': [('BOT', 2), ('P600', 2), ('REF', 2)],
    'Tienda Doña Rosa (demo)': [('P360', 4), ('B7T', 3)],
    'Panadería La Espiga (demo)': [('B7L', 4), ('P600', 1)],
    'Minimercado El Paso (demo)': [('P360', 5), ('HIE', 2)],
}
EXTRAS = {  # se agrega una visita sí y otra no
    'Minimercado El Paso (demo)': ('REF', 2),
    'Tienda Doña Rosa (demo)': ('HIE', 1),
}
AVERIAS = [  # día (1 = el primero), distribuidor preferido, producto, cantidad, descripción
    (3, 'nicolas', 'P360', 1, 'Bolsas rotas en el transporte'),
    (8, 'camilo', 'BOT', 1, 'Botellón fisurado al descargar el camión'),
    (10, 'nicolas', 'B7L', 1, 'Bolsa pinchada'),
]
LOTES = [(1, 'BOT'), (6, 'BOT'), (11, 'BOT'), (2, 'P360'), (9, 'P360'), (3, 'P600'), (10, 'P600'),
         (4, 'B7L'), (12, 'B7L'), (5, 'B7T'), (7, 'HIE'), (8, 'REF')]
COMPRAS = [  # día, insumo, cantidad, precio unitario
    (1, 'Bolsa de reempaque para pacas', 300, 120),
    (4, 'Tapas botellones', 200, 300),
]
DIA_BAJA = 8          # baja de 1 botellón (misma historia que la avería del día 8)
DIA_REGALIA = 6
DIA_DESCUADRE = 5
FALTANTE = 'P360'     # producto con 1 faltante en la planilla que queda por validar
CONTEO_INICIAL = {'BOT': (3, 8, 3, 0), 'CAN': (52, 34, 50, 0)}  # si no hay un conteo previo
LLENO_BOT = (2, 3)      # botellones llenos al cierre: base + (día % ciclo)
CLIENTES_CAN = (48, 4)  # canastillas en clientes al cierre: base + (día % ciclo); el resto, en planta


def dias_habiles_previos(dia, n=DIAS_HISTORIA):
    """Los n días de lunes a sábado anteriores a `dia`, en orden."""
    dias, actual = [], dia - timedelta(days=1)
    while len(dias) < n:
        if actual.weekday() != 6:
            dias.append(actual)
        actual -= timedelta(days=1)
    return sorted(dias)


def unidades_a_producir(codigo, vendido, perdido):
    """Total de las dos semanas, para que la detección encuentre lo planeado: Botellón ~6 % más
    que lo vendido (leve), Paca 360 ~20 % (moderado), Refresco 3 menos (crítico: falta registrar
    un lote) y el resto dentro del 5 % (sin hallazgo). Hay margen para los pasos en vivo de la
    guía (10 botellones producidos y unas pocas entregas). `perdido` = averías + regalías + faltantes."""
    if codigo == 'REF':
        return max(1, vendido - 3)
    if codigo == 'BOT':
        total = math.ceil(vendido * 1.06)
    elif codigo == 'P360':
        total = math.ceil(vendido * 1.25)
    else:
        total = vendido + math.floor((vendido - 1) * 0.05 / 0.95)
    return max(total, vendido + perdido)


def _momento(fecha, hora, minuto=0):
    return timezone.make_aware(datetime.combine(fecha, time(hora, minuto)))


def _pesos(valor):
    return '$ ' + f'{int(valor):,}'.replace(',', '.')


class Command(BaseCommand):
    help = 'Agrega dos semanas de operación simulada encima de los datos reales (sustentación)'

    def add_arguments(self, parser):
        parser.add_argument('--dia', required=True,
                            help='Día de la demostración (AAAA-MM-DD); la historia termina el día hábil anterior')
        parser.add_argument('--dry-run', action='store_true',
                            help='Ejecuta todo y revierte al final (no guarda nada)')

    def handle(self, *args, **options):
        try:
            dia = date.fromisoformat(str(options['dia']))
        except ValueError:
            raise CommandError('--dia debe tener el formato AAAA-MM-DD, por ejemplo 2026-11-26.')
        dias = dias_habiles_previos(dia)
        self.dias = dias

        with transaction.atomic():
            ref = self._verificar(dias)
            self._avisar_movimientos_previos()
            plan = self._planear(dias)
            self.conteo = defaultdict(int)
            self._escribir(plan, ref)
            self._resumen(dia, options['dry_run'])
            if options['dry_run']:
                transaction.set_rollback(True)

    # --------------------------------------------------------------- verificación
    def _verificar(self, dias):
        errores = []
        productos = {c: Producto.objects.filter(nombre__iexact=n).first() for c, n in PRODUCTOS.items()}
        faltan = [PRODUCTOS[c] for c, p in productos.items() if p is None]
        if faltan:
            errores.append('Faltan productos de los datos reales: ' + ', '.join(faltan))

        clientes = {n: Cliente.objects.filter(nombre__iexact=n).first() for n in CLIENTES_REALES}
        faltan = [n for n, c in clientes.items() if c is None]
        if faltan:
            errores.append('Faltan clientes de los datos reales: ' + ', '.join(faltan))

        usuarios = {}
        for clave, (username, rol) in USUARIOS.items():
            usuario = Usuario.objects.filter(username__iexact=username, is_active=True).first()
            if usuario is None or usuario.rol != rol:
                errores.append(f'Falta el usuario «{username}» activo con rol {rol}.')
            usuarios[clave] = usuario

        insumos = {nombre: Insumo.objects.filter(nombre__iexact=nombre).first() for _, nombre, _, _ in COMPRAS}
        faltan = [n for n, i in insumos.items() if i is None]
        if faltan:
            errores.append('Faltan insumos de los datos reales: ' + ', '.join(faltan))

        categorias = {n: c.categoria for n, c in clientes.items() if c}
        categorias.update({n: cat for n, cat, _ in CLIENTES_DEMO})
        precios, sin_precio = {}, set()
        for nombre, categoria in categorias.items():
            codigos = {c for c, _ in CANASTAS[nombre]} | ({EXTRAS[nombre][0]} if nombre in EXTRAS else set())
            for codigo in codigos:
                if productos.get(codigo) is None:
                    continue
                precio = PrecioPorCategoria.objects.filter(categoria=categoria, producto=productos[codigo]).first()
                if precio is None:
                    sin_precio.add(f'{PRODUCTOS[codigo]} ({categoria})')
                else:
                    precios[(categoria, codigo)] = precio.precio
        if sin_precio:
            errores.append('Faltan precios por categoría: ' + ', '.join(sorted(sin_precio)))

        if (Cliente.objects.filter(nombre__endswith='(demo)').exists()
                or Produccion.objects.filter(lote__startswith='DEMO-').exists()):
            errores.append('Ya hay datos de demostración cargados. Para recargarlos, restaure el backup '
                           'que tomó antes de la primera carga.')
        for anio in sorted({d.year for d in dias}):
            if anio_cerrado(anio):
                errores.append(f'El año {anio} está cerrado (cierre anual): no se pueden crear registros.')
        if MovimientoActivo.objects.filter(fecha__in=dias).exists():
            errores.append(f'Ya hay conteos de activos registrados entre el {dias[0]:%d/%m/%Y} y el '
                           f'{dias[-1]:%d/%m/%Y}; la historia demo usa esas fechas.')

        if errores:
            raise CommandError('No se cargó nada:\n  - ' + '\n  - '.join(errores))
        return {'productos': productos, 'clientes': clientes, 'usuarios': usuarios,
                'insumos': insumos, 'precios': precios}

    def _avisar_movimientos_previos(self):
        previos = {
            'producciones': Produccion.objects.count(),
            'compras': CompraInsumo.objects.count(),
            'planillas': Planilla.objects.count(),
        }
        if any(previos.values()):
            detalle = ', '.join(f'{n} {que}' for que, n in previos.items() if n)
            self.stdout.write(self.style.WARNING(
                f'Aviso: la base ya tenía movimientos ({detalle}). Se cargan igual, pero las cifras '
                f'no van a coincidir exactamente con las de la guía.'))

    # ---------------------------------------------------------------------- plan
    def _planear(self, dias):
        """Arma toda la historia en memoria: visitas, averías, cargues y lotes."""
        planillas = []
        por_cliente = defaultdict(int)
        n_planillas = defaultdict(int)
        n_visita = 0
        for d, fecha in enumerate(dias):
            for clave, dias_semana, n_visitas, rotacion in RUTAS:
                if fecha.weekday() not in dias_semana:
                    continue
                k = n_planillas[clave]
                n_planillas[clave] += 1
                visitas = []
                for v in range(n_visitas):
                    nombre = rotacion[(k * n_visitas + v) % len(rotacion)]
                    lineas = [list(linea) for linea in CANASTAS[nombre]]
                    if (d + v) % 3 == 0:
                        lineas[0][1] += 1
                    if nombre in EXTRAS and por_cliente[nombre] % 2 == 1:
                        lineas.append(list(EXTRAS[nombre]))
                    por_cliente[nombre] += 1
                    if n_visita % 8 == 5:
                        modalidad = Entrega.ModalidadPago.CREDITO
                    elif n_visita % 5 == 2:
                        modalidad = Entrega.ModalidadPago.NEQUI
                    else:
                        modalidad = Entrega.ModalidadPago.EFECTIVO
                    visitas.append({'cliente': nombre, 'lineas': lineas, 'modalidad': modalidad})
                    n_visita += 1
                planillas.append({'dia': d + 1, 'fecha': fecha, 'distribuidor': clave,
                                  'visitas': visitas, 'averias': [], 'pendiente': False})

        ultimo = [p for p in planillas if p['dia'] == len(dias) and p['distribuidor'] == 'nicolas'][0]
        ultimo['pendiente'] = True
        for dia_n, preferido, codigo, cantidad, descripcion in AVERIAS:
            del_dia = [p for p in planillas if p['dia'] == dia_n]
            destino = next((p for p in del_dia if p['distribuidor'] == preferido), del_dia[0])
            destino['averias'].append((codigo, cantidad, descripcion))

        vendido, perdido = defaultdict(int), defaultdict(int)
        for p in planillas:
            entregado, averiado = defaultdict(int), defaultdict(int)
            for visita in p['visitas']:
                for codigo, cantidad in visita['lineas']:
                    entregado[codigo] += cantidad
            for codigo, cantidad, _ in p['averias']:
                averiado[codigo] += cantidad
            codigos = list(dict.fromkeys(list(entregado) + list(averiado)))
            faltante = (FALTANTE if FALTANTE in codigos else codigos[0]) if p['pendiente'] else None
            p['cargas'] = []
            for i, codigo in enumerate(codigos):
                sobrante = 1 + (i + p['dia']) % 2
                devuelto = sobrante - (1 if codigo == faltante else 0)
                p['cargas'].append((codigo, entregado[codigo] + averiado[codigo] + sobrante, devuelto))
                vendido[codigo] += entregado[codigo]
                perdido[codigo] += averiado[codigo] + (1 if codigo == faltante else 0)
        perdido['BOT'] += 1  # la regalía

        lotes = []
        for codigo in PRODUCTOS:
            dias_lote = [d for d, c in LOTES if c == codigo]
            total = unidades_a_producir(codigo, vendido[codigo], perdido[codigo])
            base, resto = divmod(total, len(dias_lote))
            for i, dia_n in enumerate(dias_lote):
                lotes.append((dia_n, codigo, base + (1 if i < resto else 0)))
        return {'planillas': planillas, 'lotes': lotes}

    # ------------------------------------------------------------------ escritura
    def _escribir(self, plan, ref):
        dias = self.dias
        u = ref['usuarios']
        self.clientes = dict(ref['clientes'])
        for nombre, categoria, direccion in CLIENTES_DEMO:
            cliente = Cliente.objects.create(nombre=nombre, telefono='', direccion=direccion,
                                             categoria=categoria, autoriza_datos=True)
            Cliente.objects.filter(pk=cliente.pk).update(creado_en=_momento(dias[0], 6))
            self.clientes[nombre] = cliente
            self.conteo['clientes demo'] += 1

        previo = {}
        for tipo in CONTEO_INICIAL:
            # El más reciente; en la misma fecha gana el de fin de jornada ('FIN' < 'INI').
            ultimo = (MovimientoActivo.objects.filter(tipo_activo=tipo, fecha__lt=dias[0])
                      .order_by('-fecha', 'momento').first())
            previo[tipo] = ((ultimo.cantidad_en_planta_lleno, ultimo.cantidad_en_planta_vacio,
                             ultimo.cantidad_en_clientes, ultimo.cantidad_baja)
                            if ultimo else CONTEO_INICIAL[tipo])

        self.ultimo_lote = {}
        self.visitas_credito = 0
        for dia_n, fecha in enumerate(dias, start=1):
            for i, (d, nombre, cantidad, precio) in enumerate(COMPRAS, start=1):
                if d == dia_n:
                    self._compra(i, fecha, ref['insumos'][nombre], cantidad, precio, u['prod'])
            orden = 0
            for d, codigo, cantidad in plan['lotes']:
                if d == dia_n:
                    self._lote(fecha, orden, ref['productos'][codigo], codigo, cantidad, u['prod'])
                    orden += 1
            for tipo in CONTEO_INICIAL:
                self._conteo(fecha, 'INI', tipo, previo[tipo], u['prod'])
            for planilla in plan['planillas']:
                if planilla['dia'] == dia_n:
                    self._planilla(planilla, ref, u)
            if dia_n == DIA_REGALIA:
                self._regalia(fecha, ref['productos']['BOT'], u['prod'])
            if dia_n == DIA_DESCUADRE:
                self._descuadre(fecha, dias[min(dia_n, len(dias) - 1)], u['admin'])
            for tipo in CONTEO_INICIAL:
                previo[tipo] = self._conteo_fin(dia_n, fecha, tipo, previo[tipo], u['prod'])

    def _compra(self, i, fecha, insumo, cantidad, precio, usuario):
        compra = CompraInsumo.objects.create(
            fecha=fecha, insumo=insumo, cantidad=Decimal(cantidad), precio_unitario=Decimal(precio),
            proveedor='Proveedor de demostración', factura=f'DEMO-{i:03d}', registrado_por=usuario)
        Insumo.objects.filter(pk=insumo.pk).update(stock_actual=F('stock_actual') + compra.cantidad)
        CompraInsumo.objects.filter(pk=compra.pk).update(creado_en=_momento(fecha, 6, 40))
        self.conteo['compras'] += 1

    def _lote(self, fecha, orden, producto, codigo, cantidad, usuario):
        lote = Produccion.objects.create(
            fecha=fecha, lote=f'DEMO-{fecha:%m%d}-{codigo}', producto=producto,
            cantidad_producida=cantidad, observaciones=f'Lote {MARCA}', registrado_por=usuario)
        for receta in RecetaProducto.objects.filter(producto=producto).select_related('insumo'):
            consumo = (receta.cantidad_por_unidad * cantidad).quantize(Decimal('0.01'))
            insumo = Insumo.objects.get(pk=receta.insumo_id)
            if insumo.stock_actual < consumo:
                raise CommandError(f'Stock insuficiente de «{insumo.nombre}» para el lote {lote.lote}: '
                                   f'hay {insumo.stock_actual} y se necesitan {consumo}. No se cargó nada.')
            ConsumoInsumo.objects.create(produccion=lote, insumo=insumo, cantidad=consumo)
            Insumo.objects.filter(pk=insumo.pk).update(stock_actual=F('stock_actual') - consumo)
        Produccion.objects.filter(pk=lote.pk).update(creado_en=_momento(fecha, 7, 0) + timedelta(minutes=40 * orden))
        self.ultimo_lote[codigo] = lote
        self.conteo['lotes'] += 1

    def _conteo(self, fecha, momento, tipo, conteo, usuario, minuto=0):
        lleno, vacio, clientes, baja = conteo
        movimiento = MovimientoActivo.objects.create(
            fecha=fecha, momento=momento, tipo_activo=tipo, cantidad_en_planta_lleno=lleno,
            cantidad_en_planta_vacio=vacio, cantidad_en_clientes=clientes, cantidad_baja=baja,
            observaciones=f'Conteo {MARCA}', registrado_por=usuario)
        hora = 6 if momento == 'INI' else 18
        MovimientoActivo.objects.filter(pk=movimiento.pk).update(
            creado_en=_momento(fecha, hora, 5 if tipo == 'CAN' else 0))
        self.conteo['conteos de activos'] += 1
        return movimiento

    def _conteo_fin(self, dia_n, fecha, tipo, inicio, usuario):
        _, _, clientes, baja = inicio
        total = sum(inicio)
        nueva_baja = 1 if (tipo == 'BOT' and dia_n == DIA_BAJA) else 0
        baja += nueva_baja
        if tipo == 'CAN':
            # Canastillas: «vacías en planta» no aplica (MovimientoActivoForm lo deja en 0).
            base, ciclo = CLIENTES_CAN
            clientes = min(base + dia_n % ciclo, total - baja)
            fin = (total - clientes - baja, 0, clientes, baja)
        else:
            base, ciclo = LLENO_BOT
            lleno = min(base + dia_n % ciclo, total - clientes - baja)
            fin = (lleno, total - lleno - clientes - baja, clientes, baja)
        movimiento = self._conteo(fecha, 'FIN', tipo, fin, usuario)
        if nueva_baja:
            baja_activo = BajaActivo.objects.create(
                movimiento=movimiento, cantidad=1, motivo=BajaActivo.Motivo.ROTURA,
                descripcion='Botellón fisurado al descargar el camión (registro de demostración)',
                registrado_por=usuario)
            BajaActivo.objects.filter(pk=baja_activo.pk).update(creado_en=_momento(fecha, 18, 10))
            self.conteo['bajas de activos'] += 1
        return fin

    def _planilla(self, datos, ref, u):
        fecha, productos, precios = datos['fecha'], ref['productos'], ref['precios']
        es_camilo = datos['distribuidor'] == 'camilo'
        planilla = Planilla.objects.create(
            fecha=fecha, distribuidor=u[datos['distribuidor']], observaciones=f'Planilla {MARCA}',
            estado=Planilla.Estado.PENDIENTE_VALIDACION if datos['pendiente'] else Planilla.Estado.VALIDADA)
        Planilla.objects.filter(pk=planilla.pk).update(
            creado_en=_momento(fecha, 6, 45 if es_camilo else 30), actualizado_en=_momento(fecha, 17, 30))
        for codigo, cargado, devuelto in datos['cargas']:
            CargaRuta.objects.create(planilla=planilla, producto=productos[codigo],
                                     cantidad_cargada=cargado, cantidad_devuelta=devuelto)
        for v, visita in enumerate(datos['visitas']):
            cliente = self.clientes[visita['cliente']]
            estado_pago = None
            if visita['modalidad'] == Entrega.ModalidadPago.CREDITO and not datos['pendiente']:
                self.visitas_credito += 1
                estado_pago = {1: 'pagado', 2: 'abono', 4: 'pagado'}.get(self.visitas_credito)
            for linea, (codigo, cantidad) in enumerate(visita['lineas']):
                entrega = Entrega.objects.create(
                    planilla=planilla, cliente=cliente, producto=productos[codigo], cantidad=cantidad,
                    precio_unitario=precios[(cliente.categoria, codigo)], modalidad_pago=visita['modalidad'])
                Entrega.objects.filter(pk=entrega.pk).update(
                    creado_en=_momento(fecha, 8, 30 if es_camilo else 0) + timedelta(minutes=25 * v + linea))
                self.conteo['entregas'] += 1
                if visita['modalidad'] == Entrega.ModalidadPago.CREDITO:
                    self._credito(entrega, cliente, fecha, estado_pago)
        for codigo, cantidad, descripcion in datos['averias']:
            Averia.objects.create(planilla=planilla, producto=productos[codigo], cantidad=cantidad,
                                  descripcion=descripcion)
            self.conteo['averías'] += 1
        self.conteo['planillas'] += 1

    def _credito(self, entrega, cliente, fecha, estado_pago):
        monto = entrega.subtotal
        saldo, pagado, fecha_pago = monto, False, None
        if estado_pago == 'pagado':
            saldo, pagado, fecha_pago = Decimal('0'), True, min(fecha + timedelta(days=3), self.dias[-1])
        elif estado_pago == 'abono':
            abono = Decimal(int(monto / 2 / 1000) * 1000) or (monto / 2).quantize(Decimal('1'))
            saldo = monto - abono
        credito = Credito.objects.create(cliente=cliente, entrega=entrega, monto=monto,
                                         saldo_pendiente=saldo, pagado=pagado, fecha_pago=fecha_pago)
        Credito.objects.filter(pk=credito.pk).update(fecha_creacion=fecha)
        self.conteo['créditos'] += 1

    def _regalia(self, fecha, producto, usuario):
        regalia = Regalia.objects.create(
            fecha=fecha, producto=producto, produccion=self.ultimo_lote.get('BOT'), cantidad=1,
            destinatario='Colegio Esmeralda', motivo=Regalia.Motivo.OBSEQUIO_CLIENTE,
            observaciones=f'Regalía {MARCA}', registrado_por=usuario)
        Regalia.objects.filter(pk=regalia.pk).update(creado_en=_momento(fecha, 10))
        self.conteo['regalías'] += 1

    def _descuadre(self, fecha, dia_resuelto, admin):
        descuadre = Descuadre.objects.create(
            fecha=fecha, tipo=Descuadre.TipoDescuadre.ACTIVOS_CLIENTES, severidad=Descuadre.Severidad.LEVE,
            descripcion=(f'Conteo de canastillas del {fecha:%d/%m/%Y}: faltaban 2 al cierre; aparecieron '
                         f'en la bodega de insumos (registro de demostración).'),
            diferencia=Decimal('2'), resuelto=True, es_automatico=False, detectado_por=admin,
            resuelto_en=_momento(dia_resuelto, 9, 30))
        Descuadre.objects.filter(pk=descuadre.pk).update(creado_en=_momento(fecha, 18, 30))
        self.conteo['descuadres'] += 1

    # -------------------------------------------------------------------- resumen
    def _resumen(self, dia, dry_run):
        inicio_mes = dia.replace(day=1)
        del_mes = Entrega.objects.filter(planilla__fecha__gte=inicio_mes, planilla__fecha__lte=dia)
        validadas = sum(e.subtotal for e in del_mes.filter(planilla__estado=Planilla.Estado.VALIDADA))
        por_validar = sum(e.subtotal for e in del_mes.exclude(planilla__estado=Planilla.Estado.VALIDADA))
        creditos = (Credito.objects.filter(entrega__planilla__estado=Planilla.Estado.VALIDADA, pagado=False)
                    .aggregate(t=Sum('saldo_pendiente'))['t'] or 0)
        produccion = (Produccion.objects.filter(fecha__gte=inicio_mes, fecha__lte=dia)
                      .aggregate(t=Sum('cantidad_producida'))['t'] or 0)
        alertas = [i.nombre for i in Insumo.objects.filter(activo=True, stock_actual__lte=F('stock_minimo'))]

        prefijo = '[DRY-RUN, nada se guardó] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f'\n{prefijo}Datos de demostración del {self.dias[0]:%d/%m/%Y} al {self.dias[-1]:%d/%m/%Y} '
            f'({len(self.dias)} días hábiles):'))
        for que, n in self.conteo.items():
            self.stdout.write(f'  {que:<22} {n}')
        self.stdout.write(self.style.SUCCESS(f'\nCifras para comparar con la guía (tablero del {dia:%d/%m/%Y}):'))
        self.stdout.write(f'  unidades producidas del mes  {produccion}')
        self.stdout.write(f'  ventas validadas del mes     {_pesos(validadas)}')
        self.stdout.write(f'  por validar                  {_pesos(por_validar)}')
        self.stdout.write(f'  créditos pendientes          {_pesos(creditos)}')
        self.stdout.write(f'  insumos bajo el mínimo       {", ".join(alertas) or "ninguno"}')
        self.stdout.write('  disponible en planta:')
        for producto in Producto.objects.filter(activo=True).order_by('nombre'):
            self.stdout.write(f'    {producto.nombre:<36} {disponible_en_planta(producto)}')
