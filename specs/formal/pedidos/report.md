# Edición compartida de un pedido

**Resultado del 9 de diciembre de 2026.** Con dos clientes autorizados y hasta tres versiones del mismo pedido, TLC exploró 2,448 estados distintos (5,333 generados, profundidad 15). La cola terminó vacía. Las cuatro propiedades se mantuvieron en todos los estados alcanzados. El modelo admite reposo explícito cuando se agotan las acciones habilitadas. [Especificación](OrderEdits.tla) · [Configuración](OrderEdits.cfg)

| Propiedad del modelo | Qué significa para la persona |
| --- | --- |
| `NoLostEdit` | Cada edición aceptada partió de la versión vigente. Alguien que leyó una versión anterior tendrá que volver a leer antes de guardar. |
| `RevocationRespected` | El historial del cliente deja de recibir ediciones desde que se confirma su revocación. El otro cliente puede seguir trabajando. |
| `CurrentConsent` | Un cambio de versión invalida la aprobación anterior de la dueña. |
| `OneIntentPerRevision` | La reserva local corresponde a la versión aprobada y sólo ocurre una vez por versión, aun si el servicio vuelve a intentarlo. |

La [traza en Mermaid](chart.mmd) se extrajo de diez estados consecutivos del grafo verificado. Ambos clientes leen la versión 1. La dueña la aprueba. El chat guarda la versión 2 y se invalida aquella aprobación. La laptop lee la versión nueva y sigue operando después de revocar el chat. La dueña aprueba la versión 3 y el servicio registra una intención. El estado inicial tiene huella `8870260526725534190` y el final `-2397621864960464153` con `-fp 0`.

## El contraejemplo en una escena

La dueña y su ayudante consultan el pedido en la versión 1. La dueña cambia la fecha y guarda la versión 2. El ayudante sigue viendo la versión 1 en su laptop. Si pudiera guardar esa copia completa, restauraría por accidente la fecha anterior. Un contraejemplo es una secuencia concreta que rompe la promesa «nadie pisa un cambio sin enterarse». La regla pide comparar la versión que leyó la persona con la que está guardada ahora. Ante una diferencia, se recupera la revisión actual y se permite volver a proponer el cambio. En el modelo, al quitar esa comparación, TLC encontró un caso aún más corto: un mismo cliente leyó una vez y logró escribir dos veces desde aquella lectura. El ejemplo de dos personas ilustra el mismo fallo.

## Reproducir desde la raíz del repositorio

Se usó Java 26.0.1 con TLC 2.19, distribución oficial v1.7.4. La jar puede descargarse una vez y la verificación se ejecuta localmente. Los archivos derivados se guardan en `work/`, fuera de Git. [Distribución de TLA+](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4)

```sh
mkdir -p work/tlc
curl --fail --location --output work/tlc/tla2tools-1.7.4.jar https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar
echo '936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88  work/tlc/tla2tools-1.7.4.jar' | shasum -a 256 -c -
java -cp work/tlc/tla2tools-1.7.4.jar tlc2.TLC -workers 1 -fp 0 \
  -metadir work/tlc/run -dump dot work/tlc/pedidos \
  -config specs/formal/pedidos/OrderEdits.cfg specs/formal/pedidos/OrderEdits.tla
```

## Controles de sensibilidad

Se ejecutaron tres copias temporales, cada una con una única modificación. TLC encontró una violación en tres acciones después del estado inicial en cada copia.

| Regla retirada en la copia | Contraejemplo mínimo observado |
| --- | --- |
| Comparar la versión leída antes de editar | Leer, editar, volver a editar con la misma lectura. Falla `NoLostEdit`. |
| Comprobar revocación antes de editar | Leer, revocar ese cliente, editar con el cliente revocado. Falla `RevocationRespected`. |
| Invalidar aprobación al editar | Leer, aprobar, editar. Falla `CurrentConsent`. |

La verificación trata cada escritura como un paso atómico. La base de datos real debe conseguir esa atomicidad. El modelo cubre un pedido y autorizaciones de cliente. Quedan fuera la red, la API de Pey, el pago, la identidad de empleados, el reparto de pedidos entre comercios, la disponibilidad en WhatsApp y la probabilidad de compra. El siguiente control es ejecutar dos transacciones competidoras en PostgreSQL con los escenarios del [contrato](../../../docs/CONTRACT.md#edición-compartida-e-invitaciones).
