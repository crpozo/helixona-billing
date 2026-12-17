# B04 – Open Claim Surveillance and Escalation · Spec de implementación (v2)

**Fuentes revisadas:**
- Video `Billing Workflow Weekly Meeting-20261110_140108-Meeting Recording (B04).mp4` (33:11). La parte del B04 va de 8:30 a 33:00 aproximadamente; antes se habla del Billing Checklist y de la lista de bots. Se revisó por fotogramas en cada cambio de pantalla y se cruzó con la transcripción minuto a minuto. Las pantallas están **descritas en texto en la sección 14**: las imágenes no se comparten porque muestran datos de pacientes.
- **Lo construido y probado para el B02 (sección 0)**: el lector `claimlogs` ya funciona contra eCW real.
- Transcripción `Billing Workflow Weekly Meeting - B04.txt`.
- Diagrama `B04 Open Claim Surveillance and Escalation.html`.
- `Status Code & TAT 12012026.xlsx` (Excel 12/01) y, en el video, la hoja **`SOP+-281-29 (1).xlsx` → pestaña "Claim Status Codes"**, que es otra versión de la tabla.
- Reporte del agente del B00 sobre el repo `helixona-agent` (commit `0fbb2dd`) y lo visto en el dashboard (bot **Priority** ya desplegado).
- Spec del B02 v3 (`../B02/B02 - Implementation Spec.md`): mismas pantallas de eCW.

**Marcas de origen:** **[Código]** repo · **[Video]** visto en pantalla · **[Transcripción]** dicho por Kai/Vignesh · **[HTML]** diagrama · **[Excel]** Excel 12/01 · **[SOP]** hoja vista en el video · **[Propuesta]** decisión de diseño mía (no es requisito) · **[Pendiente]** sin confirmar.

> Esta spec no contiene nombres de pacientes. Los claims de ejemplo se identifican solo por número.

---

## 0. Punto de partida: lo que ya existe y funciona (B02, diciembre 2026) **[Código][Probado]**

El B04 **no empieza de cero**. Para el B02 ya se construyó y se probó contra eCW real lo siguiente (rama desplegada `c4a4ccf` o posterior):

| Pieza | Dónde | Estado |
|---|---|---|
| Lector compartido de claims (rol `claimlogs`, tarea `claim_logs_sync`) | `src/claimlogs/run.py` | Lee la lista completa (9.928 claims en ~11 min) y abre los claims nuevos o con estado cambiado, en tandas de 300 con reanudación |
| Lector de Billing Logs | `src/ecw/billing_logs.py` | Radio por texto, todas las páginas ("No. of Results" = 30), tipo de fila por la **celda Log Type** (el scope trae `LogType '1'` y el tipo real está en `LogCategory`) |
| Reglas del B02 (parser "Changed From/from", fechas, días, TAT, cerrados) | `src/submission/status_rules.py` | Parser tolerante con las variantes ya vistas |
| TAT, alias, feriados, zona horaria (`America/Los_Angeles`) y lista `closed` | `data/claim_tat.json` | Configurable |
| Tabla DynamoDB | `helixona-claim-ledger` | Un registro por claim |
| Pestaña "Submission", `/api/submission` y CSV | `dashboard.py` | Funcionando |
| Re-login solo si la URL está bajo `/login/` y se ve el campo de usuario | `src/claimlogs/run.py` | Corregido (antes daba falsos positivos) |
| Lectura incompleta = no leído | — | No pisa datos, cuenta como error y se reintenta |

**Universo confirmado:** All Claims con el operador de Balance **vacío** → **9.928** claims (16-12-2026). Con `>= 0` salen 9.744; con `> 0`, que es el valor por defecto, 7.141.

**Tiempo medido:** unos 10,6 s por claim con Claim Status y Claim Submission. Abrir además Follow Up Logs le sumará unos segundos **[Pendiente medir]**.

**Problema conocido del lector (tanda del 16-12):** en algunos claims, Claim Submission lee menos filas que el total (por ejemplo, 2 de 4). Sospecha: se descartan como "duplicadas" filas reales con la misma fecha y hora. **El B04 debe usar la versión corregida.**

**Por eso el B04 se construye así:**
1. **Extender `claimlogs`** para que, en la **misma** apertura del claim, lea también el **encabezado** (Claim Date) y los **Follow Up Logs** (sección 3, pasos 2 y 3). No se agrega una segunda pasada por eCW.
2. Crear **`src/surveillance/rules.py`** y la **pestaña nueva "Surveillance"**, que lee `helixona-claim-ledger`. Esta pestaña **no abre eCW**.
3. Agregar un **disparador de relectura propio del B04** (sección 6). Una nota nueva no cambia el estado del claim, así que la regla del B02 ("abrir si cambió el estado") no la detecta.

---

## 1. Qué hace (y qué NO hace)

- Hoy no hay nada que avise cuándo hay que volver a trabajar un claim. Vignesh saca el reporte completo, lo "congela", el equipo trabaja todos y se vuelve a empezar. Él mismo dice que "no es la forma correcta" **[Transcripción 1469s]**.
- El bot debe, **cada día**, revisar los claims abiertos y entregar una lista priorizada **[Transcripción 1492s]**:
  1. **Nunca seguido:** el Follow Up Log está vacío **[Transcripción 899s][Video]**.
  2. **Atrasado:** desde el último trabajo (nota de seguimiento o cambio de estado) pasaron más días que el TAT del estado actual **[Transcripción 744–1077s]**.
  3. Orden: **antigüedad y balance**, de mayor a menor ("un claim sin seguimiento por 7 meses va primero") **[Transcripción 857s, 1509s]**.
  4. Enviar el registro y la alerta al **dueño del estado** **[Transcripción 1355s][HTML]**.
  5. **Re-chequeo:** si en la siguiente corrida el claim sigue en el mismo estado y pasado de su TAT, vuelve a marcarse **[Transcripción 1309s, 1909s]**.
- **No hace:** no trabaja el claim, no escribe notas, no cambia estados. "El humano decide" **[Transcripción 1822s][HTML]**. Solo lectura: nunca OK, F6, F7 ni F8; siempre Cancel **[Propuesta, regla F0]**.

---

## 2. Relación con el bot Priority y con el B02 (leer primero)

El repo **ya tiene** un bot que hace casi lo mismo **[Código / dashboard]**:
- Pestaña **Priority** — "Claim priorities · Open claims by age, the overdue first".
- Tarea `claim_priority`: "Prioritize open claims: aging P1–P4, overdue by SLA". Lista los claims con balance, fecha cada uno con sus **Billing Logs o follow-up notes**, los agrupa P1–P4 y marca los que pasan del SLA del estado.
- ⚠️ La variante "Prioritize **all** open claims" **ejecuta Claims IPE All, que crea claims** en eCW. B04 nunca debe usar esa variante; solo la de "without creating claims".

**Decisión: B04 va en una pestaña NUEVA**, como lo pidió el cliente **[Cliente, vía Carlos]**. La recomendación anterior era "Priority corregido" y queda descartada.
- Se reutiliza el código de Priority que sirva, pero la pestaña, la tarea y los datos son del B04.
- Priority queda como está hasta que el B04 se valide. Después **se retira**, para no tener dos pestañas midiendo el atraso con resultados distintos. Su única función propia, Claims IPE All (crear claims), corresponde al B00.

Diferencias entre lo que hace Priority hoy y lo que necesita el B04:

| Tema | Priority hoy [Código] | B04 necesita | Origen |
|---|---|---|---|
| Lector de Billing Logs | Lee el texto del popup, fechas `MM/DD/YYYY`, sin filtro Log Type, sin paginar | Lector estructurado: radio **Claim Status**, todas las páginas (10 por página), fechas **`MM-DD-YYYY HH:MM:SS`** | [Video] (igual que B02, sección 3b) |
| Follow Up Logs | Busca un botón por texto ("Billing Logs", "Claims Logs", "Logs"…) | Abrir **"Logs"** del panel Follow up (no "Claims Logs" del menú izquierdo). Fechas **`YYYY-MM-DD HH:MM:SS`** (otro formato) | [Video] |
| "Nunca seguido" | — | Follow Up Logs vacío → alerta propia | [Transcripción][Video] |
| Última actividad | Fecha más reciente que encuentre | `max(última nota de Follow Up, último cambio de Claim Status)` | [Transcripción 1137s, 1190s] + [Propuesta] |
| Antigüedad | P1–P4 por edad | Dos edades: **por DOS** (hoy − Service Date) y **por Claim Date** (hoy − Claim Date) | [Transcripción 630–689s] |
| Dueño por estado | — | Columna "Category" de la hoja SOP (Payer / Billing Team / Practice) + persona | [SOP][Transcripción 1355s] |
| Alerta y re-chequeo | Solo dashboard | Registro diario por dueño; reaparece si sigue atrasado | [Transcripción][HTML] |
| Horario | Manual | Diario | [Transcripción 1492s] |
| Universo | "All Claims · Balance > 0" | Lista completa con el operador de Balance vacío (9.928, ya lo hace `claimlogs`). **Abierto = estado que no está en la lista `closed`** (hoy Paid in Full y Settled) | [Probado] + [Propuesta] |

**Con el B02:** la misma lectura de Billing Logs (Claim Status). El B02 mide "días en el estado"; el B04 mide "días sin trabajo". **Ya resuelto:** hay un solo lector compartido (`claimlogs`) que hace una sola pasada por claim y alimenta a los dos (sección 0).

---

## 3. Flujo en eCW, paso a paso

### Paso 1 – Lista de claims
- Bot: hash `/mobiledoc/jsp/webemr/webpm/claimLookup.jsp`, funciones de `src/denials/ecw.py` **[Código]**.
- Filtros que mostró Vignesh **[Video 1633–1666s]**:
  - **Service Dt(s)** `07/01/2025` ("cuando empezó Helixona") **To** hoy.
  - **Claim Status** = `All Claims`.
  - **Balance:** el primer dropdown (el operador) **en blanco** y el monto en `0.0` → trae todos. El 11/10/2026 salieron **9.446 claims, en 473 páginas de 20** **[Video]**, y el 16/12/2026, **9.928** **[Probado]**. Según Vignesh, de unos 10.000 siguen abiertos entre 4.000 y 5.000 **[Transcripción 1450s]**. **Ya lo hace `claimlogs`.**
  - Resto de filtros vacíos; casillas Locked/Unlocked/Finance Charge/Voided/Statement Hold/Zero Charge marcadas **[Video]**.
- Vignesh mencionó **exportar** la lista ("you can export this data") y Kai prefirió filtrar **[Transcripción 1670s]**. **[Pendiente]** ¿El export trae Claim Date o fecha de último cambio? Si sí, ahorraría trabajo.
- La tabla **no** muestra fecha del último cambio de estado: "hay que entrar a cada claim" **[Transcripción 1841–1850s][Video]**.
- Columnas: COLL, CLAIM #, SERVICE DATE, PVDR, PATIENT, PAYER, STATUS, CHARGES, PMTS/ADJS, ADJUSTMENT, WITHHELD, BALANCE **[Video]**. **Claim Date no está en la lista**; solo en la ventana del claim **[Video]**. **[Pendiente]** ¿Está en el scope de Angular de la fila?

### Paso 2 – Abrir el claim
- `_open_claim_popup_via_lookup` / `_close_claim_popup` (Cancel) **[Código]**.
- Datos a leer del encabezado **[Video]**: Claim No, **Service Date**, **Claim Date**, **Claim Status**, payer (Insurances), balance (Total).
- Panel derecho **Follow up**: Assigned To, Start Date, Priority, Status, Claim Action, Recall After, Due Date, Notes, y los botones **Logs** y **Billing Logs** **[Video]**. Abajo hay un resumen "Last Updated By: … Notes: …" de la última nota **[Video]**.
- ⚠️ No tocar "Ready to Submit (F6)", "Set Status to HCFA (F7)", "Set Claim to Electronic (F8)" ni OK **[Video]**.

### Paso 3 – Follow Up Logs (botón "Logs")
- Vignesh: "primero click en **logs**" (corrigió "Billing logs") **[Transcripción 701s][Video]**.
- Ventana **"Follow Up Logs"**, título "Claim No : N", columnas **DateTime · Entered By · Action · Notes**, botones Print y Close **[Video]**.
- Formato de fecha: **`2026-11-10 12:29:39`** (`YYYY-MM-DD HH:MM:SS`) **[Video]**. Distinto del de Billing Logs.
- **Vacío = nunca seguido** **[Transcripción 899s][Video: claim 9349]**.
- La columna Action estaba vacía en todos los ejemplos **[Video]**.
- Estas notas "solo están en el software, no se pueden descargar completas" **[Transcripción 899s]**.
- Cerrar con **Close** (es solo lectura; no guarda nada) **[Video]**.

### Paso 4 – Billing Logs, Log Type = Claim Status
- Necesario porque **Carlos no escribe nota** cuando envía claims; el único rastro es el cambio de estado **[Transcripción 1190s]**.
- Misma ventana que en B02 (ver B02 v3, paso 5) **[Video]**. Diferencias nuevas vistas aquí:
  - **Los radios de Log Type cambian según el claim.** Claim 2524: All, 277CA Status Update, charges, Claim Action, Claim Status, Claim Submission, Insurance, Providers. Claim 4886: **sin** 277CA Status Update **[Video]**. → Elegir el radio **por su texto**, nunca por posición.
  - **La descripción no siempre empieza igual** **[Video]**:
    - `Changed From: Insurance Accepted to Ready to Bill - Symplisend CC`
    - `Changed from Claim sent via Symplisend to Ready to Submit to Symplisend (Source : Claim, Trigger Detail: User Action)` ← "from" en minúscula, sin dos puntos, con sufijo `(Source …)`.
    - `Changed From: to Pending` ← estado anterior vacío.
  - El parser (B02 sección 4) debe ignorar mayúsculas, aceptar `From` con o sin `:`, quitar el sufijo `(Source : …)` y permitir un estado anterior vacío. **[Probado]** "Changed from" en minúscula y el estado anterior vacío ya los procesa `status_rules.py` (claims 2, 4, 7 y 65). **[Pendiente]** Falta un test con el sufijo `(Source : Claim, Trigger Detail: User Action)` del claim 2524.

### Paso 5 – Cerrar sin guardar
- Close en Follow Up Logs, ✕ en Billing Logs, **Cancel** en el claim **[Código][Propuesta]**.

---

## 4. Reglas

### 4.1 Antigüedad (dos medidas) **[Transcripción 630–693s]**
- `aging_dos = hoy − Service Date`
- `aging_claim = hoy − Claim Date` (fecha en que se postearon los cargos)
- **[Pendiente]** ¿Cuál se usa para ordenar? El HTML lo dejó abierto. **[Propuesta]** Guardar las dos; ordenar por `aging_dos`.

### 4.2 Última actividad **[Transcripción 1137s] + [Propuesta]**
- `last_note_at` = DateTime más reciente del Follow Up Log.
- `last_status_change_at` = Date/Time más reciente de Billing Logs (Claim Status), todas las páginas.
- `last_work_at = max(last_note_at, last_status_change_at)`.
- Vignesh: el plazo corre "desde el último trabajo", no desde la fecha de servicio **[Transcripción 1131–1137s][HTML]**.

### 4.3 ¿Alerta?
| Caso | Resultado |
|---|---|
| Follow Up Log vacío | `NEVER_FOLLOWED_UP` → alerta **[Transcripción][Video]** |
| `días_desde(last_work_at) > TAT(estado actual)` | `OVERDUE` → alerta **[Transcripción]** |
| Dentro del TAT | Sin alerta (ej. claim 4886, cambiado ese mismo día) **[Transcripción 1899s]** |
| Estado sin TAT o retirado | `NO_TAT` → reportar, no alertar **[Propuesta]** |

- **[Pendiente]** ¿"Nunca seguido" aplica aunque el claim tenga cambios de estado recientes (como 9349, creado hace 9 días y en Pending)? El TAT de Pending decide: con 3–5 días hábiles ya estaría atrasado; con 30 días no.
- Días calendario o hábiles según el TAT del estado; límite exacto en "3–5": ver sección 5.

### 4.4 Prioridad **[Transcripción 857s, 1509s] + [Propuesta]**
1. Atrasados y nunca seguidos primero.
2. Dentro de ellos: mayor `aging_dos`, luego mayor balance.
3. **[Propuesta]** Mantener P1–P4 del bot Priority si Kai ya lo aprobó; si no, este orden simple.

### 4.5 Dueño y alerta
- La hoja SOP tiene la columna **Category**: Payer, Billing Team o Practice **[SOP]**.
- "Practice" se reparte entre personas: algunos estados los revisa Tom, otros Karina, otros Lee, otros Carlos. Ready to Submit to Symplisend es de **Carlos** **[Transcripción 1355–1389s]**.
- **[Propuesta]** Config `status → {category, owner}`. Mientras falte la persona: agrupar por Category.
- **[Pendiente]** Canal de la alerta (correo, Teams, dashboard). Hoy el repo no notifica nada **[Código]**. Primer paso: pestaña + CSV por dueño.

### 4.6 Estados retirados
- **Ready to Submit to Symplisend** y **Ready to Bill - Symplisend CC** existieron solo por la auditoría de Blue Shield (desde fines de abril, ~6 meses). La auditoría terminó hace menos de 3 semanas; ahora todo va por **Ready to Submit (Electronic)** **[Transcripción 1728–1775s]**.
- Pero el **11/10/2026 aún había claims** en Ready to Submit to Symplisend (2524) y el equipo los estaba pasando a Ready to Submit (Electronic) (4886) **[Video]**. → **[Propuesta]** Seguir vigilándolos hasta que lleguen a 0.
- En la hoja SOP hay filas en **rojo** (estados retirados) **[SOP]**: Code Correct Error, EV Pending, To AM Team, To Annex AR, To Billing Team, To Coding Team, To Credentialing, To Karina, Waiting for Denial, Submitted to Symplisend, Submitted, **In Appeal**, Paid, Print HCFA, Requires review - eligibility, Revision required - Symplisend. **[Pendiente]** ¿Rojo = retirado? (inferido, no dicho).

---

## 5. Tabla de estados: tres versiones que no coinciden

| Estado | Transcripción (11/10) | Hoja SOP (video) | Excel 12/01 | HTML |
|---|---|---|---|---|
| Pending | 3–5 días hábiles | (no visto) | 30 Days | 3–5 d.h. |
| ERA Payer Denied | 3–5 d.h. | (no visto) | 3–5 d.h. | 3–5 d.h. |
| Insurance Rejected | 3–5 d.h. | 3–5 d.h. · Billing Team | 3–5 d.h. | 3–5 d.h. |
| In Process | 30 días | 30 Days · Payer | 30 Days | cada 30 días |
| Insurance Accepted | después de 30 días | 30 Days · Payer | 30 Days | 30 días |
| In Appeal | 45 días | **fila roja** | 30 Days | 45 días |
| Ready to Submit (Electronic) | Kai propuso 5 días | **TAT vacío** · Billing Team | **1 Day** | 3–5 d.h. |
| Ready to Submit to Symplisend | 3–5 d.h. · Carlos | 3–5 d.h. · Practice | 3–5 d.h. | (retirado) |
| Ready to Bill - Symplisend CC | — | 3–5 d.h. · Practice | 3–5 d.h. | (retirado) |
| 277 Finalized, 277 Review, 277 Timeout, Underpayment | — | sí (3–5 d.h.) | **no están** | — |
| Pending with Errors | — | 30 Days · Billing Team | 30 Days | — |
| Requires further review | — | 3–5 d.h. · Billing Team | 2 Business Days | — |

- La hoja SOP es la única con **dueño (Category)** y **explicación** de cada estado **[SOP]**.
- Vignesh prometió una versión **limpia y estandarizada** **[Transcripción 1955s]**. El Excel 12/01 parece ser esa versión (es posterior), pero **perdió la columna Category**. **[Pendiente]** Pedir el 12/01 con Category/dueño.
- **[Propuesta]** Config única versionada `status_rules` compartida por B02 y B04: `nombre · alias · TAT · tipo (calendario/hábil) · category · owner · retirado`.

---

## 6. Arquitectura **[Propuesta]**, alineada al repo

- **Lector compartido `claimlogs` [Código, ya existe]:** se **extiende**, no se duplica. En la misma apertura del claim, además de Claim Status y Claim Submission, lee:
  - El **encabezado** del claim: Claim Date (que no está en la lista), Service Date y estado.
  - Los **Follow Up Logs** (botón "Logs" del panel Follow up), con el módulo nuevo `src/ecw/follow_up_logs.py`. Tabla DateTime / Entered By / Action / Notes, fechas `YYYY-MM-DD HH:MM:SS`; vacía = nunca seguido.
  - Todo se guarda en el mismo registro de `helixona-claim-ledger`.
  - Regla de integridad del B02: si Follow Up Logs no se leyó completo, el claim **no** se marca como leído.
- **Pestaña nueva "Surveillance" [Cliente]**, con `/api/surveillance` y CSV (uno general y uno por dueño). El cálculo vive en `src/surveillance/rules.py` y se hace al abrir la pestaña, igual que el B02. **No abre eCW.** Nunca usa `create: true` ni Claims IPE All.
- **Reutiliza [Código]:** todo lo de la sección 0, además de BrowserManager, login, AWSClient, `run_status` y el bucle SQS.
- **Disparador de relectura del B04 [Propuesta]** (el que señaló el agente: una nota nueva no cambia el estado). Cada corrida diaria abre, en este orden y dentro del presupuesto de la noche:
  1. Los claims **nuevos** o con **estado cambiado** (regla del B02).
  2. **Verificar antes de alertar:** los claims abiertos que, según el registro, **ya estarían atrasados o nunca seguidos**. Antes de mostrarlos como alerta se relee su Follow Up Log, por si alguien escribió una nota hoy. Se ordenan por prioridad: primero los más antiguos y de mayor saldo.
  3. Los claims abiertos que **vencerían su TAT en los próximos 2 días**.
  - Los que no alcancen a releerse esa noche se muestran con la marca "dato de hace N días".
  - La corrida completa semanal sigue atrapando todo lo demás.
- **Horario:** el mismo EventBridge del lector (todavía sin instalar), diario.
- **Re-login y reanudación:** ya existen en `claimlogs`.
- **Datos:** DynamoDB con `_run`, `_summary`, `_history`, `claim#<n>` (incluye `last_note_at`, `last_note_by`, `last_status_change_at`, `aging_dos`, `aging_claim`, `owner`, `alert`, `first_alert_at`, `times_alerted`).
- **Escalamiento:** `times_alerted` sube en cada corrida en que sigue atrasado → el dashboard muestra "alertado N veces desde X" **[Propuesta]**. Qué pasa si se ignora no se discutió **[Pendiente]**.
- **Salida:** pestaña nueva del B04 con columnas Claim #, Patient, Payer, Status, Owner, DOS, Claim Date, Aging DOS, Aging Claim, Balance, Última nota (fecha · quién), Último cambio de estado, Días sin trabajo, TAT, Alerta, Veces alertado; CSV por dueño.

---

## 7. Excepciones **[Propuesta]**
`NEVER_FOLLOWED_UP`, `OVERDUE`, `NO_TAT`, `RETIRED_STATUS`, `UNPARSED_DESCRIPTION`, `STATUS_MISMATCH`, `READ_ERROR` (2 reintentos y sigue). Una corrida nunca se detiene por un claim.

---

## 8. Contradicciones entre fuentes
1. **TAT de Pending:** 3–5 d.h. (Vignesh) vs 30 días (Excel 12/01).
2. **In Appeal:** 45 días (Vignesh/HTML) vs 30 días (Excel) vs fila roja (SOP).
3. **Ready to Submit (Electronic):** 1 día (Excel) vs 5 días (Kai) vs 3–5 d.h. (HTML) vs vacío (SOP).
4. **Nombre:** `Ready to Submit (Electronic)` en eCW (dropdown y log) vs `Ready to Submit - Electronic` en ambas hojas **[Video]**.
5. **Universo:** Priority usa Balance > 0 **[Código]**; Vignesh dejó Balance en blanco (todos) **[Video]**.
6. **Día de la semana:** Kai dice "hoy es lunes", pero el 11/10/2026 es martes. Sin impacto, salvo para probar días hábiles.
7. Transcripción "it wasn't in process" sobre el claim 2524: en Billing Logs su estado antes del 11/10 era **Claim sent via Symplisend** (desde 07-01-2026), TAT 30 días **[Video]**. Mismo TAT; la conclusión (atrasado) no cambia.

## 9. Preguntas para Kai / Vignesh
1. ¿Antigüedad por DOS o por Claim Date para ordenar?
2. TAT definitivo de Pending, In Appeal y Ready to Submit (Electronic); ¿"3–5" alerta a los 3 o a los 5?
3. Excel 12/01 **con** la columna de dueño (Category) y la persona por estado (Tom, Karina, Lee, Carlos, equipo de Vignesh).
4. ¿Cuenta como "trabajo" solo la nota, solo el cambio de estado, o el más reciente de ambos? (Propuesta: el más reciente.)
5. "Abierto" = balance > 0, o estado distinto de Paid in Full / Settled / etc.
6. Canal y frecuencia de la alerta; qué pasa si una alerta se ignora (escalamiento).
7. ¿Hasta cuándo vigilar los estados de Symplisend?
8. El video de B04 que Vignesh mandó a Carlos hace un mes: ¿agrega algo a esta reunión? **[Transcripción 543s]**
9. ¿Cuándo se retira la pestaña Priority, una vez validado el B04? ¿Se aprueba el lector compartido (`claimlogs`) para el B02 y el B04?

## 10. Verificar en eCW (el agente, con un probe de solo lectura, igual que en el B02)

**Ya resuelto con el B02:**
- Operador de Balance vacío → 9.928 claims.
- Los radios de Log Type cambian según el claim (algunos no tienen "Claim Submission").
- Las variantes "Changed from" y "From:" con estado anterior vacío.
- Las filas de la lista no tienen scope; se leen por celdas.

**Falta verificar:**
1. Selector del botón **"Logs"** del panel Follow up (⚠️ no confundirlo con "Billing Logs" ni con "Claims Logs" del menú izquierdo del claim) y de la ventana "Follow Up Logs":
   - ¿Las filas están en el scope de Angular?
   - ¿Pagina? ¿Tiene "Total Counts"?
   - ¿Cómo se cierra (botón Close)?
2. Claim Date en el encabezado de la ventana del claim: selector y formato.
3. El resumen "Last Updated By: <usuario> <fecha y hora> Notes: …" del panel Follow up: ¿coincide siempre con la última fila de Follow Up Logs? Si coincide, la relectura de "verificar antes de alertar" podría leer solo ese resumen, sin abrir la ventana de logs.
4. Qué trae el **export** de la lista de claims (¿Claim Date? ¿fecha de la última nota?). Si las trae, el disparador sería mucho más barato.
5. Tiempo por claim leyendo las **tres** cosas: Claim Status, Claim Submission y Follow Up Logs.
6. Probe con los claims **9349, 2524 y 4886** (sección 12) más 2 tomados de la lista.

---

## 11. Pseudocódigo **[Propuesta]**

```python
def run_b04(today):
    rules = load_status_rules()               # TAT, tipo, category, owner, retirado
    prev = load_claims_state()
    page = browser.get_page(); _perform_ecw_login(page, ...)
    open_claims(page); set_dates(page, "07/01/2025", today)
    set_status(page, "All Claims"); set_balance_operator(page, "")   # [Pendiente] vs > 0
    set_page_size(page, "max"); lookup(page)
    for row in read_all_pages(page):
        try:
            ensure_logged_in(page)
            p = prev.get(row.claim_no)
            if needs_open(p, row, today):
                _open_claim_popup_via_lookup(page, row.claim_no)
                hdr   = read_claim_header(page)          # service_date, claim_date, status, balance
                notes = read_follow_up_logs(page)        # botón "Logs"; YYYY-MM-DD HH:MM:SS
                logs  = read_billing_logs(page, "Claim Status")   # todas las páginas
                _close_claim_popup(page)                 # Cancel, nunca OK
            else:
                hdr, notes, logs = p.hdr, p.notes, p.logs
            r = rules.get(normalize(row.status))
            last_note = max((n.at for n in notes), default=None)
            last_chg  = max((l.at for l in logs), default=None)
            last_work = max(d for d in (last_note, last_chg) if d) if (last_note or last_chg) else None
            alert = ("NEVER_FOLLOWED_UP" if not notes else
                     "NO_TAT" if r is None else
                     "OVERDUE" if days_between(last_work, today, r.type) > r.tat else None)
            upsert_claim(row, hdr, last_note, last_chg, last_work, r, alert,
                         aging_dos=(today - hdr.service_date).days,
                         aging_claim=(today - hdr.claim_date).days)
        except Exception as e:
            record_error(row.claim_no, e)
    export_by_owner(today)
```

---

## 12. Datos de prueba de aceptación **[Video]**
Fecha de referencia: **11/10/2026** (día de la grabación, hora EE. UU.).

| Claim | Datos vistos | Resultado esperado |
|---|---|---|
| **9349** (payer UMR) | DOS 10/31/2026 · Claim Date 11/01/2026 · Pending · balance 2.882,50 · **Follow Up Logs vacío** | `NEVER_FOLLOWED_UP`. Aging DOS = 10, aging claim = 9 (el ejemplo de Kai "10 menos 1 = 9 días") |
| **2524** (payer Blue Shield of CA) | DOS 01/20/2026 · Claim Date 01/21/2026 · balance 2.222,50. Follow Up: notas del 2026-04-02, del 2026-04-13 12:49:40 y del 2026-11-10 12:29:39, cada una de un usuario distinto del equipo. Billing Logs: 07-01-2026 18:42:40 → Claim sent via Symplisend; 11-10-2026 12:29:38 → Ready to Submit to Symplisend; 16 entradas en 2 páginas | **Corrido el 11/09:** estado Claim sent via Symplisend (TAT 30), última nota 04-13 (210 días), último cambio 07-01 (131 días) → `OVERDUE`. **Corrido el 11/10 después de las 12:29:** último trabajo = hoy → sin alerta |
| **4886** (payer Blue Shield of CA) | DOS 04/23/2026 · Claim Date 04/30/2026 · Billing Logs: 11-10-2026 12:24:43 "Changed from Claim sent via Symplisend to Ready to Submit (Electronic) (Source …)"; 6 entradas en 1 página; sin radio 277CA | 11/10: dentro del TAT, sin alerta (Vignesh lo dijo). 11/17: 5 días hábiles; alerta solo si la regla es `> 5` el 11/18 o `≥ 5` el 11/17 **[Pendiente]** |
| Lista Ready to Submit (Electronic) | 7 claims, todos Blue Shield (4886, 4764, 4927, 5277, 5864, 6721, …) | Total = 7 en la fecha |
| Lista All Claims, Balance en blanco | 9.446 claims, 473 páginas | Conteo de control (el 16/12/2026 ya eran 9.928) |

⚠️ Estos datos son del 11/10/2026. Para la prueba real hay que **volver a calcular los resultados esperados con la fecha del día de la prueba**, igual que hicimos con el claim 65 en el B02. Los claims pudieron cambiar de estado desde entonces.

---

## 13. Pendientes resumidos
- Decisiones: sección 9.
- Verificación técnica: sección 10.
- El Excel de TAT con dueño (sección 5).
- Aprobación del lector compartido `claimlogs` y del retiro de Priority después de validar el B04 (sección 2).

---

## 14. Descripción de las pantallas (del video) **[Video]**

No se comparten imágenes porque muestran datos de pacientes. Lo que sigue es la descripción en texto, sin datos de pacientes.

**14.1 Ventana del claim (claim 9349, estado Pending)**
- Es la misma ventana descrita en la spec del B02 (sección 13.5).
- **Encabezado:** Claim No, **Service Date** y **Claim Date** (con calendario), Claim Status (dropdown editable, **no tocar**).
- **Panel derecho "Follow up":** botones **"Logs"** y **"Billing Logs"** lado a lado. Debajo, la caja "Last Updated By: <usuario> <fecha y hora> Notes: …".
- **Botones que NO se tocan:** "Ready to Submit (F6)", "Set Status to HCFA (F7)", "Set Claim to Electronic (F8)" y OK. Se cierra con **Cancel**.

**14.2 Ventana "Follow Up Logs" vacía (claim 9349)**
- Se abre con el botón **"Logs"** del panel Follow up.
- Título con "Claim No : <n>".
- Tabla con las columnas **DateTime · Entered By · Action · Notes**, **sin ninguna fila** → el claim nunca tuvo seguimiento.
- Botones **Print** y **Close**. Se cierra con Close, que no guarda nada.

**14.3 Ventana "Follow Up Logs" con notas (claim 2524)**
- La misma ventana, con 3 filas.
- **DateTime** en formato `YYYY-MM-DD HH:MM:SS`, por ejemplo `2026-11-10 12:29:39`.
- **Entered By:** el nombre del usuario del equipo.
- **Action:** vacío en todas las filas.
- **Notes:** texto libre.

**14.4 Hoja "SOP+-281-29 (1).xlsx", pestaña "Claim Status Codes"** (vista en el video; transcrita aquí)
- Columnas: **Category · Claim Status Code · Explanation · TAT**. Las filas marcadas "(ROJA)" tienen el fondo rojo y las columnas Category, Explanation y TAT vacías.
- Las filas 15–17 y 33–44 no se vieron.

| Fila | Category | Claim Status Code | Explanation | TAT |
|---|---|---|---|---|
| 2 | Payer | 277 Accepted | Claim has been received by the payer | 30 Days |
| 3 | Payer | 277 Finalized | Claim has been finalized by the payer | 3-5 business days |
| 4 | Payer | 277 Pending | Claim is in process | 30 Days |
| 5 | Billing Team | 277 Rejected | Claim has been rejected by the payer | 3-5 business days |
| 6 | Payer | 277 Review | Claim has been sent back for review | 3-5 business days |
| 7 | Billing Team | 277 Timeout | Claim has been returned due to network / connectivity issues | 3-5 business days |
| 8 | Payer | 997 Accepted | Claim has been received by the payer | 30 Days |
| 9 | Billing Team | 997 Rejected | Claim has been rejected by the payer | 3-5 business days |
| 10 | Billing Team | Underpayment | Claim has been underpaid by the payer and it needs to be appealed | 3-5 business days |
| 11 | Payer | Claim sent via Symplisend | Claims that have been mailed through Symplisend along with the notes (New Submission and corrected claim submission) | 30 Days |
| 12 | Payer | Clearinghouse Accepted | Claim has been accepeted by Waystar | 30 Days |
| 13 | Billing Team | Clearinghouse Rejected | Claim has been rejected by Waystar | 3-5 business days |
| 14 | (ROJA) | Code Correct Error | — | — |
| 18–28 | (ROJAS) | EV Pending, To AM Team, To Annex AR, To Billing Team, To Coding Team, To Credentialing, To Karina, Waiting for Denial, Submitted to Symplisend, Submitted, In Appeal | — | — |
| 29 | Payer | In Process | Claim is still in process with the payer / or sent back for review and requires additional for processing | 30 Days |
| 30 | Payer | Insurance Accepted | Payer has accepted the claim for processing | 30 Days |
| 31 | Billing Team | Insurance Rejected | Payer has rejected the claim on their front end | 3-5 business days |
| 32 | (ROJA) | Paid | — | — |
| 45 | Billing Team | Pending with Errors | Claim has been created for the encounter with errors identified by ECW and needs to be billed out | 30 Days |
| 46 | (ROJA) | Print HCFA | — | — |
| 47 | Practice | Ready to Bill - Symplisend CC | Corrected claim that needs to be sent out to Blue Shield using Symplisend along with the documentation | 3-5 business days |
| 48 | Billing Team | Ready to Submit - Electronic | Once claims are coded correctly along with right fee schedule, claims needs to be moved to this status (Except Blue Shield CA) | **(vacío)** |
| 49 | Practice | Ready to Submit to Symplisend | Fresh claims that needs to be sent out to Blue Shield using Symplisend along with the documentation | 3-5 business days |
| 50 | Billing Team | Requires further review | Denied / Rejected claims that needs manual review by Billing Lead | 3-5 business days |
| 51–52 | (ROJAS) | Requires review - eligibility, Revision required - Symplisend | — | — |

⚠️ **Ojo: algunos estados en rojo siguen apareciendo en los logs reales del B02.** "Submitted", "To Coding Team", "To Annex AR" y "Print HCFA" están en los historiales de los claims 7 y 65. Además, "Submitted" sigue en el dropdown de eCW. "Rojo" parece significar "ya no se usa para trabajar", no "no existe". El parser debe conocerlos igual.

**14.5 Billing Logs con Log Type = Claim Status (claim 2524)**
- Es la misma ventana descrita en la spec del B02 (sección 13.7).
- Radios en este claim: All, 277CA Status Update, charges, **Claim Action**, Claim Status, Claim Submission, Insurance, Providers.
- 16 entradas en 2 páginas, de 10 por página.
- Variante del texto: `Changed from Claim sent via Symplisend to Ready to Submit to Symplisend (Source : Claim, Trigger Detail: User Action)`.

**14.6 Lista All Claims con el operador de Balance vacío**
- Pantalla Claims (spec del B02, sección 13.2), con el primer dropdown de Balance en blanco y el valor `0.0`.
- "Total Counts : 9446", en 473 páginas de 20 (11/10/2026).

**14.7 Parte baja del dropdown Claim Status**
- Va de "Paid to Patient" hasta "Ready to Submit (Electronic)" y "Ready to Submit to Symplisend". La lista completa de 51 opciones está en la spec del B02, sección 14.1.

**14.8 Lista filtrada por Ready to Submit (Electronic)**
- 7 claims (11/10/2026), todos de Blue Shield of California, entre ellos el 4886.

**14.9 Billing Logs del claim 4886**
- **No** tiene el radio "277CA Status Update".
- 6 entradas en 1 página.
- Último cambio: `11-10-2026 12:24:43`, "Changed from Claim sent via Symplisend to Ready to Submit (Electronic) (Source …)".
