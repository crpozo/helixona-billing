# B02 – Submission and Payer-Acknowledgment Monitor · Spec de implementación (v3)

**Fuentes revisadas:**
- Videos `Part 1 of 2.mp4` (3:32) y `Part 2 of 2.mp4.mp4` (0:56). Grabados el 2026-11-24 (Teams, "B01/B02 Workflow walkthrough"). Revisados fotograma por fotograma y cruzados con la transcripción. Las pantallas están **descritas en texto en la sección 13**. Las imágenes no se comparten porque muestran datos de pacientes.
- Transcripciones `.txt` de ambas partes.
- Diagrama `B02 - Submission and Payer-Acknowledgment Monitor.html`.
- `Status Code & TAT 12012026.xlsx`.
- Reporte del agente del B00 sobre el repo `helixona-agent` (commit `0fbb2dd`, rama `claude/beautiful-bardeen-l8d6qk`).

**Marcas de origen** (cada punto lleva una):

| Marca | Significado |
|---|---|
| **[Código]** | Ya existe en el repo `helixona-agent`, según el reporte del agente |
| **[Video]** | Visto en pantalla en la grabación |
| **[Transcripción]** | Dicho por Kai o Vignesh |
| **[Excel]** | Viene de la tabla de TAT |
| **[Propuesta]** | Decisión de diseño mía; NO es un requisito del cliente. Se puede cambiar |
| **[Pendiente]** | No confirmado; hay que preguntar o verificar en eCW |

---

## 1. Qué hace (y qué NO hace)

- Cada día revisa todos los claims y calcula cuánto tiempo lleva cada uno en su estado actual. Lo compara con el tiempo límite de ese estado para que el equipo vea cuáles merecen prioridad **[Transcripción]**.
- Agrega dos fechas de submission como columnas, sin importar el estado actual **[Transcripción, Part 2]**.
- Entrega un dashboard o lista ordenable, del que más tiempo lleva al que menos **[Transcripción]**.
- **No** decide qué hacer con un claim atrasado: "es otra cosa" (Kai) **[Transcripción]**.
- Es solo lectura: no cambia estados, no escribe notas y no da OK en ninguna ventana **[Propuesta, alineado con la regla F0 "read-only por defecto"]**.

---

## 2. Entorno de eCW

- **Lo que se ve en el video:** eCW **versión 12**, ambiente **Production**. Vignesh lo usa dentro de un Windows Cloud PC, pero **ese es su puesto de trabajo, no el del bot** **[Video]**.
- **Dónde corre el bot:** en AWS EC2, con Google Chrome real (Playwright o patchright, `headless=False`). Entra directo a `https://…ecwcloud.com/mobiledoc/jsp/webemr/login/newLogin.jsp`, sin VPN ni Citrix **[Código]**.
- **Login:** Turnstile resuelto con 2Captcha, captcha de texto e imagen de seguridad. Las credenciales están en Secrets Manager, en `prod/helixona/ecw_credentials` **[Código]**.
- **Cómo navega:** eCW es una SPA hecha en AngularJS. Los bots no hacen clic en el menú: cambian `window.location.hash` **[Código]**.
- En la barra superior hay contadores (P, N, E, S, D, R, I, L, M) y en la barra lateral izquierda los íconos Favorites, Menu, Practice, PHM, Registry, Referrals, Messages, Documents, **Billing**, Analytics y University **[Video]**.

---

## 2b. Arquitectura del bot B02 (alineada al repo)

### Qué se reutiliza tal cual **[Código]**
| Pieza | Dónde |
|---|---|
| Chrome con perfil propio por bot | `src/ecw/browser.py` · `BrowserManager` |
| Login, captchas y cierre del aviso "data loading error" | `src/main.py` · `_perform_ecw_login`, `_dismiss_ecw_data_error` |
| SQS, Secrets Manager y DynamoDB | `src/aws/clients.py` · `AWSClient`, `QUEUE_BY_ROLE` |
| Estado de la corrida para el dashboard | `src/run_status.py` |
| Bucle SQS y ruteo por `BOT_ROLE` / `task_type` | `src/main.py` · `process_message` |
| Pantalla Claims: abrirla, fechas, estado, tamaño de página, Lookup, leer todas las páginas | `src/denials/ecw.py` · `open_claims`, `set_dates`, `set_status`, `set_page_size`, `lookup`, `read_all_pages` |
| Abrir y cerrar un claim por número | `src/main.py` · `_open_claim_popup_via_lookup`, `_close_claim_popup` (cierra con Cancel) |
| Alta del host (pantalla, VNC, cola) y unidad systemd | `infra/setup_denials_host.sh`, `infra/helixona-agent-encounters.service` (como plantilla) |
| Patrones del B00 | Progreso por pasos en `_run`; "cero solo si eCW lo dice"; no actuar si no se leyó todo; pestaña con `/api/<bot>` y CSV |

### Qué hay que crear **[Propuesta]**
| Pieza | Propuesta |
|---|---|
| **Lector compartido con el B04 (F0)** | Un solo rol, **`BOT_ROLE=claimlogs`**, con su cola `helixona-agent-tasks-claimlogs` y el mensaje `{"task_type": "claim_logs_sync", "since": "07/01/2025", "full": false}`. Recorre eCW una vez al día, de forma incremental, y guarda en DynamoDB **`helixona-claim-ledger`**, por claim: los datos de la lista, el historial de Claim Status y de Claim Submission, y los Follow Up Logs (estos los necesita el B04). Módulos: `src/ecw/billing_logs.py` y `src/ecw/follow_up_logs.py`. Motivo: leer unos 9.700 claims toma entre 33 y 60 h (probe), y no se puede hacer dos veces |
| Reglas del B02 | `src/submission/rules.py` lee el registro y calcula días en el estado, TAT, atraso y fechas de envío. **No abre eCW** |
| Pestañas | **Pestaña nueva por bot**, como pidió el cliente: B02 "Submission" y B04 "Surveillance" (se hace después). **Ahora solo se construye la del B02.** Priority sigue igual hasta que se valide el B04 y después se retira |
| Host | Pantalla y noVNC libres (p. ej. `:108` / `6089`; **[Pendiente]** confirmar cuáles están libres) y servicio `helixona-agent-claimlogs` (el lector compartido) |
| **Horario** | **EventBridge Scheduler** que publica el mensaje en la cola todos los días a una hora fija. El B00 no tiene horario, y un monitor no sirve si se corre a mano. Se mantiene también el botón manual en el dashboard |
| Lector de Billing Logs | Nuevo y estructurado (sección 3, paso 5). **No** reutilizar el de Priority tal cual (ver la sección 3b) |
| Datos | Tabla DynamoDB `helixona-claim-ledger`, compartida con el B04 (sección 7) |
| Dashboard | Pestaña "Submission", con `/api/submission` y `/api/submission.csv` |
| **Re-login a mitad de corrida** | El B00 no lo necesita porque dura menos de un minuto **[Código]**. El B02 abrirá miles de claims y correrá durante horas: antes de cada claim debe detectar si eCW volvió a la pantalla de login y, si es así, llamar otra vez a `_perform_ecw_login` y continuar desde el claim pendiente |
| Reanudación | Guardar en `_run` el último claim procesado, para que una corrida caída pueda seguir desde ahí y no empezar de cero |

---

## 3. Flujo en eCW, paso a paso

### Paso 1 – Abrir Claims
- **Cómo lo hace el bot [Código]:** `window.location.hash = '/mobiledoc/jsp/webemr/webpm/claimLookup.jsp'` y espera a que aparezca `input[id^="claimLookupIpt"]`. Ya está resuelto en `src/denials/ecw.py`.
- **Lo que hace una persona [Video]:**

1. En la barra lateral izquierda, click en el ícono **Billing**. Se abre un menú de 3 columnas **[Video]**.
2. Click en **Claims**, que tiene el atajo **CTRL + ALT + VC** **[Video]**.
   - ⚠️ No confundir con **Claims Status**, que está en el mismo menú, un poco más abajo, y es otra pantalla **[Video]**.
   - El menú también trae Encounters, Payments (CTRL+ALT+VA), ERA, 997/999 File Status, Denial Management y Alert Dashboard, entre otros **[Video]**.

### Paso 2 – Filtros de la pantalla "Claims" (nombres exactos de los campos)
| Campo | Valor | Origen |
|---|---|---|
| Appt Provider(s) | ☑ All (por defecto) | [Video] |
| **Service Dt(s)** | `07/01/2025` **To** hoy (formato MM/DD/YYYY) | [Video][Transcripción] |
| Place of Service | vacío | [Video] |
| **Claim Status** | (dropdown, ver abajo) | [Video] |
| Assigned to, Patient, Insurance, Facility, Assigned to User, Claim No, Payer #, Collection Cycle | vacíos | [Video] |
| Type | All | [Video] |
| Balance | **`>=` `0`**. Por defecto viene `>` `0.0`, que **excluye unos 2.600 claims con saldo 0** (7.141 contra 9.744). Si se deja vacío devuelve 0 claims | [Probe] |
| Claim Status | **Fijarlo siempre en `All Claims`**: al abrir la pantalla viene en `Encounters Without Claims` | [Probe] |
| No. of Result | **50** (opciones: 20, 30, 40, 50) → unas 195 páginas | [Probe] |
| Show Claims Not in Collection | ☐ | [Video] |
| Consider 'Exclude from Collection' Patients | ☑ | [Video] |
| Casillas sobre la tabla: Locked Claims, Unlocked Claims, Finance Charge Claims, Voided Claims, Statement Hold, Zero Charge Claims | todas ☑ | [Video] |
| Botón | **Lookup** (azul, a la derecha) | [Video] |

**El dropdown "Claim Status"**, valores vistos en el video en este orden [Video]:
`Encounters Without Claims`, `Encounters/Claims`, **`All Claims`**, (línea en blanco), `277 Accepted`, `277 Finalized`, `277 Pending`, `277 Rejected`, `277 Review`, `277 Timeout`, `997 Accepted`, `997 Rejected`, `Appeals sent via Fax`, `Appeals sent via paper`, `Appeals sent via Portal`, `BS of CA appeals- underpayment`, `Claim / Notes sent via Fax`, `Claim / Notes sent via paper`, `Claim / Notes sent via Portal`, `Claim sent via Symplisend`, `Clearinghouse Accepted`, `Clearinghouse Rejected`, `Code Correct Error`, `Crossover`, `ERA PAYER DENIED`, `In Appeal`, `In Process`, `Insur Sent Check to Pt`, `Insurance Accepted`, `Insurance Rejected`, `Paid in Full`, `Paid to Patient`, `Paid to Provider - Not cleared`, … *(la lista sigue, pero no se mostró más abajo)*.

**Valores que ya usa el código y que no se vieron en esa parte del video [Código]:** `Ready to Submit to Symplisend`, `Pending`, `Pending With Errors`, `EOB Payer Denied`, `Waiting for Denial`, `Requires further review`, `Denied`, `Rejected`, `Payer Contact`, `Partial Payment`, `Patient`. Seguramente están más abajo en la lista; el código los busca sin distinguir mayúsculas.

- **[Pendiente]** Lista completa. El bot Denials escribe en su log `Claim Status options (N): [...]`, pero **solo las primeras 40** **[Código]**. Pedir que imprima **todas** y pegar esa línea.
- **[Video][Código]** Existe la opción **`All Claims`**.
- **[Propuesta]** Hacer **un solo Lookup con `All Claims`** y leer la columna STATUS, en vez de 40 búsquedas, una por estado.
  - Kai, en la demo, filtró por un solo estado ("Insurance Accepted").
  - En pantalla la columna STATUS sale cortada ("Appeals sent via P…"), pero el bot Denials lee el estado del **scope de Angular** (`claimStatus`), no del texto visible **[Código]**. Así se evita el corte. ⚠️ **[Probe] Contradicción:** en el probe, el scope de la fila salió **vacío** (`scope keys of a row: []`) y por eso no pudo tomar claims de la lista. Hay que arreglar la lectura de filas antes de construir (ver la sección 14).

### Paso 3 – Tabla de resultados
- **Columnas [Video]:** (checkbox), (ícono documento), COLL, **CLAIM #**, **SERVICE DATE**, PVDR, PATIENT, PAYER, **STATUS**, CHARGES, PMTS/ADJS, ADJUSTMENT, WITHHELD, BALANCE.
- **Orden por defecto:** SERVICE DATE ascendente; la flecha de orden está en esa columna **[Video]**.
- **Paginación [Video]:**
  - "No. of Result" = **20** por defecto (es un dropdown).
  - Abajo se ven "Total Counts : N", "Page X of Y" y los botones First / Prev / Next / Last.
- **Volumen real en la demo [Video]:**
  - Insurance Accepted = **1.639 claims (82 páginas)**.
  - Appeals sent via Portal = 367 claims (19 páginas).
- **Cómo lo lee el bot [Código]:** las filas son `tr[ng-repeat*="lstClaimReport"]` y los datos salen del scope de Angular: `claimNo`, `patName`, `payerName`, `serviceDate`, `cpt`, `claimStatus`, `amount`, `payment`, `NetAdj`, `balance`. El bot ya sube "No. of Result" al máximo y recorre todas las páginas (`read_all_pages`).

### Paso 4 – Abrir el claim
- **Cómo lo hace el bot [Código]:** `_open_claim_popup_via_lookup(page, claim_id)` escribe el número en `input[id^="claimLookupIpt"]`, y `_close_claim_popup` lo cierra con Cancel.
- **Lo que hace una persona:** click en el número de **CLAIM #**, que es un link subrayado **[Video][Transcripción]**.
- Se abre una ventana modal **"Claim"** con [Video]:
  - **Encabezado:** Claim No, Service Date, Claim Date, Appt Facility, Servicing Provider, Billing, Rendering, **Claim Status** (dropdown), POS.
  - **Pestañas:** ICD & CPT, Insurances & Payment, Additional Information.
  - **Panel derecho "Follow up":** Assigned To, Start Date, Priority, Status, Claim Action, Recall After, Due Date, Notes. Botones **Logs** y **Billing Logs**.
  - **Abajo:** Billing Notes, Patient Portion y Total; botones OK y Cancel.
- ⚠️ La ventana tiene botones que **cambian el estado**: "Ready to Submit (F6)", "Set Status to HCFA (F7)" y "Set Claim to Electronic (F8)". También tiene un botón **OK**, que guarda. El bot **no debe tocarlos** **[Video] + [Propuesta]**.
- **[Propuesta]** Cerrar siempre con **Cancel** o la ✕, nunca con OK.

### Paso 5 – Billing Logs
- En el panel Follow up, click en **Billing Logs** (abajo a la derecha) **[Video][Transcripción]**.
- Se abre la ventana modal **"Billing Logs"** [Video]:
  - Arriba a la derecha, las pestañas **Claim** y **Account**. **[Pendiente]** Confirmar cuál está activa por defecto; en el video "Account" se ve resaltada.
  - Filtros: Assigned to (All), Claim Date … And …, y **Claims** (dropdown con el claim actual, p. ej. `65 DOS:08/04/2025`).
  - **Logs Generated:** ◉ All ○ System ○ User. Dejarlo en **All**.
  - **Log Type** (radio): All, 277CA Status Update, charges, **Claim Status**, Claim Submission, EncPostedPaid, Insurance, Providers.
- Seleccionar **Log Type = Claim Status** **[Video][Transcripción]**.
- **Tabla [Video]:**

| Columna | Ejemplo real (claim 65) |
|---|---|
| Log Type | `Claim Status` |
| **Date/Time** | `02-06-2026 23:01:45`, con formato **MM-DD-YYYY HH:MM:SS (24h)** |
| Username | `support eclinicalworks (support)`, `Ryan Fernando (rfernando) (Inactive)` |
| **Description** | `Changed From: Clearinghouse Accepted to Insurance Accepted` |
| (ícono copiar), LOG DETAILS (link) | — |

- **Paginación de los logs [Video]:** "No. of Results" = **10** por defecto. El claim 65 tenía **15 entradas en 2 páginas**. **El bot debe leer todas las páginas**, o subir "No. of Results" al máximo.
- **Orden:** en la demo los más nuevos salían arriba, pero Kai advirtió que "usualmente, pero no siempre" **[Transcripción]**. Las columnas son ordenables (flechas en Log Type, Date/Time, Username y Description) **[Video]**.
- **[Propuesta]** Ignorar el orden visual: leer todas las filas y calcular el máximo de Date/Time.

### Paso 6 – Cerrar sin guardar
- Cerrar Billing Logs con la ✕ y la ventana Claim con **Cancel** (`_close_claim_popup`), y volver a la lista **[Código] + [Propuesta]**.

### 3b. ⚠️ El lector de Billing Logs del bot Priority no sirve tal cual para el B02
Lo que hace hoy `src/priority/ecw.py` **[Código]**, comparado con lo que muestra el video **[Video]**:

| El lector de Priority… | Pero en eCW… | Consecuencia |
|---|---|---|
| Busca la pestaña por texto: "Billing Logs", "Claims Logs", "Logs"… | **Billing Logs** es un **botón** del panel Follow up que abre una **ventana modal**. Además existen otros botones distintos: "Logs" (Follow up) y "Claims Logs" (menú izquierdo del claim) | Puede abrir el log equivocado |
| Lee todo el texto del popup | La tabla trae 8 tipos de log mezclados si no se filtra | Hay que marcar **Log Type = Claim Status** |
| Busca fechas con formato **MM/DD/YYYY** | Date/Time viene como **MM-DD-YYYY HH:MM:SS** (con guiones) | **Puede no encontrar ninguna fecha, o tomar otra fecha del texto** |
| Toma la fecha más reciente de las líneas que mencionan "Claim Status" | Hay **10 filas por página**: el claim 65 tenía 15 en 2 páginas | **Pierde entradas** si no pagina |
| No separa estado anterior y nuevo | La descripción es `Changed From: X to Y` (sección 4) | No puede sacar las fechas de Submitted ni de Clearinghouse Accepted |

**Recomendación:** escribir `src/ecw/billing_logs.py` (compartido con el B04) con un lector estructurado que haga lo siguiente:
1. Hacer click en el botón **Billing Logs** del panel Follow up.
2. Dejar Logs Generated en **All**.
3. Marcar el radio **Claim Status**.
4. Subir "No. of Results" al máximo y recorrer todas las páginas.
5. Leer cada fila (de preferencia del scope de Angular, como en Claims) y separar fecha, hora, usuario y descripción.

**[Pendiente]** Revisar si este problema también afecta hoy los resultados del bot Priority.

---

## 4. Leer la columna Description (crítico)

**Formato visto [Video]:** `Changed From: <estado anterior> to <estado nuevo>`.

⚠️ **Hay una trampa al separar por " to ":** varios estados tienen la palabra "to" dentro del nombre **[Video]**. Ejemplos reales del claim 65:
- `Changed From: Ready to Submit (Electronic) to Submitted`
- `Changed From: Submitted to Clearinghouse Accepted`
- `Changed From: To Annex AR to Ready to Submit (Electronic)`
- `Changed From: Insurance Rejected to To Coding Team`

**[Propuesta]** Separar usando la **lista de estados conocidos**:
- Probar cada posición de " to " y quedarse con la división en que **ambos lados** sean estados conocidos (tras normalizar).
- Si ninguna división funciona → excepción `UNPARSED_DESCRIPTION` y guardar el texto crudo.

**Diferencias de nombres entre fuentes [Video][Excel]:**

| En el log | En el dropdown | En el Excel TAT |
|---|---|---|
| `Ready to Submit (Electronic)` | (no se vio) | `Ready to Submit - Electronic` |
| `ERA PAYER DENIED` (dropdown) | `ERA PAYER DENIED` | `ERA Payer Denied` |
| `To Coding Team`, `To Annex AR` | (no se vio) | **no está** |
| — | `277 Finalized`, `277 Rejected`, `277 Review`, `277 Timeout`, `997 Accepted`, `997 Rejected`, `Claim / Notes sent via Fax`, `Claim / Notes sent via paper`, `Code Correct Error`, `Paid to Patient` | **no están** |

**[Propuesta]**
- Normalizar: minúsculas, quitar espacios dobles, tratar `(Electronic)` y `- Electronic` como lo mismo.
- Mantener una tabla de alias.
- Los estados sin TAT se reportan como "sin TAT".

---

## 5. Reglas de cálculo

### 5.1 Último cambio de estado
- `last_change_at` = **mayor Date/Time** entre todas las filas con Log Type = Claim Status, en todas las páginas **[Transcripción] + [Propuesta]**.
- **Validación [Propuesta]:** el estado nuevo de esa fila debe coincidir con el STATUS de la lista. Si no coincide → `STATUS_MISMATCH`.

### 5.2 Días en estado
- Días = hoy − fecha del último cambio **[Transcripción]**.
- **Caso de prueba real [Video]:** claim 65.
  - Último cambio: `02-06-2026 23:01:45` (Clearinghouse Accepted → Insurance Accepted).
  - Video grabado el `11/24/2026`.
  - Resultado: **291 días calendario**. Coincide con lo que dijo Kai ("280 or 290 plus").
- Calendario o hábiles, según el tipo de TAT del estado **[Excel]**. Feriados: **[Pendiente]**.

### 5.3 ¿Atrasado?
- `overdue = days_in_status > tat_limit`; `days_over = days_in_status − tat_limit` **[Transcripción: comparar con el límite] + [Propuesta: fórmula]**.

### 5.4 Fechas de submission (Part 2) — corregido con el video
Lo que la transcripción entendió mal, el video lo aclara **[Video]**. En el claim 65:
- **3ª fila:** `02-06-2026 13:22:34` · `Changed From: Ready to Submit (Electronic) to Submitted` → **fecha de Submitted**.
- **2ª fila:** `02-06-2026 23:01:33` · `Changed From: Submitted to Clearinghouse Accepted` → **fecha de Clearinghouse Accepted**.

Entonces las 2 columnas son:
1. `submitted_at` = Date/Time de la entrada cuyo **estado nuevo = `Submitted`** **[Video][Transcripción]**.
2. `clearinghouse_accepted_at` = Date/Time de la entrada cuyo **estado nuevo = `Clearinghouse Accepted`** **[Video][Transcripción]**.

⚠️ **Pueden repetirse [Video]:** el claim 65 fue rechazado (`Insurance Rejected → To Coding Team`) y reenviado, y más abajo aparece otro `Clearinghouse Accepted to Insurance…` anterior. O sea, hay **varios ciclos de submission**.
- **[Propuesta]** Guardar la **última** ocurrencia (la que se muestra) y también la **primera** (en la BD).
- **[Pendiente]** Kai debe decidir cuál mostrar en el dashboard.

**[Pendiente]** Existe un Log Type **"Claim Submission"** **[Video]** que no se abrió en la demo. Podría tener las fechas de submission más directas. Verificar en eCW.

---

## 6. Tabla de TAT → configuración **[Excel]**

Parsear la columna B:

| Texto | Límite | Tipo |
|---|---|---|
| `30 Days`, `45 Days` | 30 / 45 | calendario |
| `1 Day` | 1 | **[Pendiente]** ¿calendario o hábil? |
| `2 Business Days`, `5 Business Days` | 2 / 5 | hábiles |
| `3-5 business days` | **[Propuesta]** 5 para alertar (3 como aviso temprano opcional) | hábiles |

- Guardar como config versionada, con alias de nombres (sección 4) **[Propuesta]**.
- Contradicción: B04 dice que Ready to Submit tiene un límite de 3 a 5 días hábiles; el Excel dice `1 Day` **[Pendiente]**.

---

## 7. Modelo de datos **[Propuesta]**

**En DynamoDB**, siguiendo el patrón del B00 (tabla `helixona-encounters`, con ítems `_list`, `_summary`, `_run` y `_history`) **[Código]**. Tabla `helixona-claim-ledger` (la escribe el lector `claimlogs`; la pestaña del B02 la lee y guarda su resumen en `_summary_b02`):

| item_id | Contenido |
|---|---|
| `_run` | Progreso por pasos de la corrida actual, más el último claim procesado (para reanudar) |
| `_summary` | Totales: claims leídos, atrasados por estado, sin TAT y excepciones |
| `_history` | Las últimas 60 corridas |
| `claim#<n>` | Snapshot actual del claim (los campos de `b02_claim_snapshot` de abajo), más `status_log[]` con el historial de Claim Status ya separado |

- Con esto, el upsert por `claim#<n>` es idempotente.
- Para tener historia diaria basta con `_history`. Si Kai quiere tendencia por claim, se agrega `snap#<fecha>#<n>` con TTL.

Esquema lógico de referencia:

```
b02_run
  run_id, started_at, finished_at, status (ok/partial/failed),
  claims_seen, claims_read, errors

b02_claim_snapshot            -- clave: claim_number + run_date (upsert → idempotente)
  run_date, claim_number, service_date, patient, payer, current_status, balance,
  last_change_at, last_change_from, last_change_to, last_change_user,
  days_in_status, tat_limit, tat_type, overdue, days_over,
  submitted_first_at, submitted_last_at,
  ch_accepted_first_at, ch_accepted_last_at,
  exception_code, read_at

b02_status_log                -- historial crudo; clave: claim_number + changed_at + description
  claim_number, changed_at, username, description_raw, from_status, to_status
```

---

## 8. Rendimiento **[Propuesta]**

Solo "Insurance Accepted" ya son 1.639 claims **[Video]**, y en total hay unos 10.000 **[B04]**. Abrir cada claim y paginar sus logs todos los días es lento. Por eso:
- **[Probe] Medido:** unos 12 s por claim en la operación normal (abrir 7,8 s, logs 2,0 s, vista de estado 1,8 s, cerrar 0,8 s) y 21,6 s con las vistas extra del probe. **10.000 claims tomarían entre 33 y 60 h**, así que la corrida incremental es **obligatoria**. La corrida completa inicial hay que repartirla en varias noches o en tandas, con reanudación.
- **Primera corrida:** completa.
- **Diarias:** abrir solo los claims **nuevos** o cuyo STATUS en la lista **cambió** frente al snapshot anterior. Para el resto, solo recalcular los días.
- **Una vez por semana:** corrida completa, para atrapar casos raros.
- Pausas entre claims, reintentos con backoff y reconexión si se cae la sesión.

---

## 9. Salida (dashboard o reporte)

| Columna | Origen |
|---|---|
| Claim # | [Video] lista |
| Service Date, Patient, Payer, Balance | [Video] lista · incluirlas es [Propuesta] |
| Estado actual | [Video] lista |
| Fecha del último cambio de estado | [Transcripción] log |
| Días en estado | [Transcripción] |
| TAT del estado | [Excel] |
| Días sobre el TAT / ¿atrasado? | [Transcripción: comparar] [Propuesta: columnas] |
| **Submitted (fecha)** | [Video][Transcripción Part 2] |
| **Clearinghouse Accepted (fecha)** | [Video][Transcripción Part 2] |
| Excepción | [Propuesta] |

- **Orden:** del más largo al más corto **[Transcripción]**; los atrasados primero **[Propuesta]**.
- **Formato:** Excel o CSV diario más una tabla en la BD **[Propuesta]**. Dónde vive el dashboard: **[Pendiente]**.

---

## 10. Excepciones **[Propuesta]**

| Código | Caso |
|---|---|
| `NO_STATUS_LOG` | El claim no tiene entradas de Claim Status |
| `STATUS_MISMATCH` | El último log no coincide con el STATUS de la lista |
| `UNPARSED_DESCRIPTION` | No se pudo separar "Changed From: X to Y" |
| `UNKNOWN_STATUS` | El estado no tiene TAT ni alias |
| `READ_ERROR` | Timeout o pantalla inesperada (2 reintentos y se sigue con el siguiente) |

Una corrida nunca se detiene por un solo claim.

---

## 11. Pseudocódigo **[Propuesta]**

```python
def run_b02(today):
    run = start_run()
    tat, aliases, known = load_tat_config()
    prev = load_snapshot(yesterday(today))

    page = browser.get_page(); _perform_ecw_login(page, ...)      # src/main.py
    open_claims(page)                     # src/denials/ecw.py (hash claimLookup.jsp)
    set_dates(page, "07/01/2025", today); set_status(page, "All Claims")
    set_page_size(page, "max"); lookup(page)
    rows = read_all_pages(page)           # scope Angular: claimNo, claimStatus, ...
    for row in rows:
        try:
            ensure_logged_in(page)        # NUEVO: re-login si eCW volvió al login
            p = prev.get(row.claim_no)
            if p is None or p.current_status != row.status or weekly_full(today):
                _open_claim_popup_via_lookup(page, row.claim_no)  # src/main.py
                entries = read_billing_logs(page, log_type="Claim Status")  # NUEVO
                _close_claim_popup(page)                           # Cancel, nunca OK
                parsed = [parse_changed_from(e, known, aliases) for e in entries]
                save_status_log(row.claim_no, parsed)
                last = max(parsed, key=lambda e: e.changed_at, default=None)
                subm = [e for e in parsed if e.to == "submitted"]
                cha  = [e for e in parsed if e.to == "clearinghouse accepted"]
            else:
                last, subm, cha = p.last, p.subm, p.cha
            t = tat.get(normalize(row.status, aliases))
            days = days_between(last.changed_at, today, t.type) if last and t else None
            upsert_snapshot(today, row, last, days, t, subm, cha, exceptions(row, last, t))
        except Exception as e:
            record_error(run, row.claim_no, e)
    export_report(today); finish_run(run)
```

---

## 12. Pendientes

> **Actualizado con el probe del 2026-12-16 (sección 14).**
> - **Resueltos:** puntos 1, 2 (parcial), 3, 5 y 6, y el 9 está medido.
> - **Siguen abiertos:** 4 y 8 (leer filas por scope), el paginador de Billing Logs, la redacción de "Claim Submission", la zona horaria (7) y el host (10).

**Ya resuelto con el código [Código]:**
- La navegación a Claims, los selectores de la lista, la paginación de claims, cómo abrir y cerrar un claim, y el login.
- El estado completo de cada claim se lee del scope de Angular (`claimStatus`), así que no importa que en pantalla salga cortado.

**Verificar en eCW (lo puede hacer el agente en la primera corrida de prueba):**
1. La lista completa del dropdown Claim Status: hacer que el log de Denials imprima **todas** las opciones, no solo 40.
2. El valor máximo de "No. of Results" en la ventana Billing Logs.
3. Si el filtro Balance `> 0.0` viene por defecto, si `set_*` de Denials lo cambia, y si excluye claims con balance 0. Para el B02 deben **entrar todos**.
4. Que `claimStatus` traiga el nombre completo.
5. Qué pestaña de Billing Logs está activa por defecto (Claim o Account) y si cambia el resultado.
6. Qué muestra el Log Type "Claim Submission".
7. La zona horaria de Date/Time. El usuario "support eclinicalworks" registra cambios a las 23:01.
8. Si las filas de la ventana Billing Logs se pueden leer desde el scope de Angular, como las de Claims.
9. Cuánto tarda leer un claim (abrir, logs, cerrar). Con eso se estima cuánto dura la corrida completa y se decide la hora del horario.
10. Pantalla y puerto noVNC libres en el EC2 para el rol `claimlogs`.

**Decidir con Kai o Vignesh:**
1. Días hábiles o calendario en `1 Day`; si `3-5 business days` alerta a los 3 o a los 5; qué feriados se excluyen.
2. Ready to Submit: el Excel dice 1 día y la reunión de B04 dijo de 3 a 5 días hábiles.
3. Fechas de submission con varios ciclos: ¿la primera o la última?
4. TAT para los estados que no están en el Excel (277/997, To Coding Team, To Annex AR, Code Correct Error, Paid to Patient, etc.).
5. Dónde vive el dashboard, quién lo ve, a qué hora corre y si muestra también los claims que están dentro de su TAT.

---

## 13. Descripción de las pantallas de eCW (del video) **[Video]**

Las imágenes no se comparten porque muestran datos de pacientes. Esta es la descripción en texto de lo que se ve en cada pantalla, sin datos de pacientes. Sale del video Part 1; el Part 2 muestra la misma pantalla que la 13.7.

**13.1 Menú Billing** (ícono "Billing" de la barra lateral izquierda)
- Es un panel de 3 columnas.
- **Columna 1:** 997/999 File Status, Encounters, Encounter Review, **Claims (CTRL+ALT+VC)**, Payments (CTRL+ALT+VA), ERA, **Claims Status** y Refunds.
- **Columna 2:** Accounts Lookup, Batches, Printed Claims, Patient Statements, Collection Management, Billing Alert Recall, Eligibility Admin… y Case Manager.
- **Columna 3:** Denial Management, Patient Cost Estimator, Payment Plan, Alert Dashboard, Statement Batch y Deferred Statement Batch.
- ⚠️ "Claims" y "Claims Status" son pantallas distintas. El B02 usa **Claims**.

**13.2 Pantalla Claims, arriba (filtros)**
- **Título:** "Claims", con un buscador en lenguaje natural "Claims Assistant" que no se usa.
- **Columna izquierda:**
  - Appt Provider(s), con la casilla "All" marcada.
  - Service Dt(s), con dos fechas MM/DD/YYYY y un calendario cada una ("07/01/2025" To "11/24/2026").
  - Place of Service, Claim Status (dropdown) y Assigned to.
  - Addtl. Insurance/Group Condition, con Primary.
- **Columna central:** Patient (búsqueda por Name), Insurance, Facility, Assigned to User y Claim No.
- **Columna derecha:**
  - Payer #, Type (All) y Balance: operador `>`, valor `0.0`, y una segunda condición opcional.
  - Collection Cycle.
  - Casillas "Show Claims Not in Collection" (desmarcada) y "Consider 'Exclude from Collection' Patients" (marcada).
  - No. of Statement >=.
  - Botones **Clear** y **Lookup** (azul).
- **Barra sobre la tabla:** menús Claims, Billing, Claims IPE, Lock/unLock y Copy, que **no se tocan**. A la derecha, las casillas Locked Claims, Unlocked Claims, Finance Charge Claims, Voided Claims, Statement Hold y Zero Charge Claims, todas marcadas.

**13.3 Dropdown Claim Status**
- Lista larga con barra de desplazamiento.
- Empieza con "Encounters Without Claims", "Encounters/Claims" y "All Claims", sigue una línea vacía y luego los estados en orden alfabético.
- La lista completa de 51 opciones está en la sección 14.1.

**13.4 Pantalla Claims, abajo (tabla de resultados)**
- **Columnas:** casilla, ícono de documento, COLL, CLAIM # (link subrayado), SERVICE DATE (con la flecha de orden ascendente activa), PVDR, PATIENT (link), PAYER, STATUS, CHARGES, PMTS/ADJS, ADJUSTMENT, WITHHELD y BALANCE.
- La columna STATUS corta el texto en pantalla, por ejemplo "Appeals sent via P…".
- **Pie de página:**
  - A la izquierda, el dropdown "No. of Result" (20).
  - Al centro, "Claims to be submitted: Electronic = N", "Claims Info: Total Charges = …" y "Page Info: Charges = … Balance = …".
  - A la derecha, "Total Counts : N", los botones First y Prev, "Page [n] of M", y los botones Next y Last.
- **Ejemplos vistos:**
  - Insurance Accepted: Total Counts 1.639, en 82 páginas.
  - Appeals sent via Portal: Total Counts 367, en 19 páginas.

**13.5 Ventana del claim** (modal, se abre al hacer click en CLAIM #)
- **Barra de título:** "Claim", el nombre del paciente, la fecha de nacimiento y "Acc No.". Arriba a la derecha, los botones "F/U", "Insights" y una ✕ roja.
- **Encabezado:**
  - Claim No, Service Date y Claim Date (con calendario).
  - Appt Facility, Servicing Provider, Resource, Copay, Pt. Uncovered Amt y POS.
  - Billing, Rendering y Supervisor.
  - **Claim Status**, que es un dropdown editable: **no tocarlo**.
- **Pestañas:** ICD & CPT, Insurances & Payment y Additional Information.
- **Botones de acción en la misma fila, que NO se tocan:** "Ready to Submit (F6)", "Set Status to HCFA (F7)" y "Set Claim to Electronic (F8)".
- **Cuerpo:** las tablas ICD Codes, Insurances, Labs/Diagnostic Imaging y CPT/HCPCS, con el indicador "Partial Claim" y el Fee Schedule.
- **Menú lateral izquierdo de la ventana:** Summary, Error/Validating, **Claims Logs** y Suppressed Error. ⚠️ No confundir "Claims Logs" con "Billing Logs".
- **Panel derecho "Follow up":**
  - Campos: Assigned To, Start Date, Priority, Status, Claim Action, Recall After … Day(s), Due Date y Notes.
  - Botón Clear All, "Insurance Eligibility: Not Verified, CHECK" y el botón Additional Claim Data.
  - Dos botones lado a lado: **"Logs"** a la izquierda y **"Billing Logs"** a la derecha.
  - Debajo, una caja con "Last Updated By: <usuario> <fecha y hora> Notes: …".
- **Abajo:** Billing Notes (texto libre, con el botón Add Notes), Patient Portion y Total (Charges, Payments/Adj y Balance).
- **Botonera inferior:** Header, Data, Option, Print HCFA, Adjustments, Prog. Notes y CPT Payers. A la derecha, **OK (azul, no tocar)** y **Cancel (usar este)**.

**13.6 Ventana Billing Logs con Log Type = All** (modal encima del claim)
- **Título:** "Billing Logs", el nombre del paciente, la fecha de nacimiento y "Acc No.", con una ✕ arriba a la derecha.
- Subtítulo "Billing Logs" y pestañas **Claim** y **Account** arriba a la derecha.
- **Filtros:** Assigned to (All), Claim Date … And … (con calendarios) y **Claims**, un dropdown con "<n> DOS:<fecha>".
- **Logs Generated:** ◉ All ○ System ○ User.
- **Log Type** (radios, en 2 filas): All, 277CA Status Update, charges, Claim Status / Claim Submission, EncPostedPaid, Insurance, Providers.
- **Tabla:**
  - Columnas: ícono de persona, Log Type, Date/Time, Username y Description, las cuatro ordenables.
  - Al final de cada fila, un ícono de copiar y el link "LOG DETAILS". Algunas filas tienen además el botón "View Status Log" (visto en el probe).
- **Pie:** "No. of Results" (dropdown, 10), "Total Counts : 103", First, Prev, "Page 1 of 11", Next y Last.
- Con All aparecen sobre todo filas "charges" del tipo "Modified <CPT> Pro Id from: … to:".

**13.7 Ventana Billing Logs con Log Type = Claim Status** (la que usa el B02)
- La misma ventana, con el radio **Claim Status** marcado.
- **Pie:** "Total Counts : 15" y "Page 1 of 2", con 10 filas por página.
- **Formato de las filas:**
  - Log Type = "Claim Status".
  - Date/Time = `MM-DD-YYYY HH:MM:SS`, en formato de 24 horas.
  - Username = "Nombre Apellido (usuario)", a veces seguido de "(Inactive)" en rojo, o "support eclinicalworks (support)" en los cambios automáticos.
  - Description = `Changed From: <estado anterior> to <estado nuevo>`. Cuando es largo, ocupa dos líneas.
- En la demo, las filas aparecen de la más nueva a la más vieja, pero eso no está garantizado. Las filas de esta página están en la tabla de abajo y en la sección 14.1.

**Datos del claim 65 para la prueba de aceptación [Video]:**

| Date/Time | Descripción |
|---|---|
| 02-06-2026 23:01:45 | Clearinghouse Accepted → Insurance Accepted ← **último cambio** |
| 02-06-2026 23:01:33 | Submitted → Clearinghouse Accepted ← **fecha Clearinghouse Accepted** |
| 02-06-2026 13:22:34 | Ready to Submit (Electronic) → Submitted ← **fecha Submitted** |
| 02-06-2026 12:49:42 | To Annex AR → Ready to Submit (Electronic) |
| 02-05-2026 20:01:07 | To Coding Team → To Annex AR |
| 02-05-2026 13:03:00 | Insurance Rejected → To Coding Team |
| … | (9 entradas más en la página 1 y la página 2) |

**Resultado esperado** (si se corre el 11/24/2026): estado Insurance Accepted, **291 días**, TAT de 30 días, atrasado por 261 días.

---

## 14. Resultados del probe Fase 0 (2026-12-16, versión `1a72579`) **[Probe]**

Corrida `submission_probe` desde el dashboard (Priority → Run & log): 63 s, solo lectura, nada cambiado en eCW. Origen: líneas `B02-PROBE` del log en vivo.

### 14.1 Resuelto

**1. Lista completa del dropdown Claim Status (51 opciones, en este orden):**
`Encounters Without Claims`, `Encounters/Claims`, `All Claims`, (vacío), `277 Accepted`, `277 Finalized`, `277 Pending`, `277 Rejected`, `277 Review`, `277 Timeout`, `997 Accepted`, `997 Rejected`, `Appeals sent via Fax`, `Appeals sent via paper`, `Appeals sent via Portal`, `BS of CA appeals- underpayment`, `Claim / Notes sent via Fax`, `Claim / Notes sent via paper`, `Claim / Notes sent via Portal`, `Claim sent via Symplisend`, `Clearinghouse Accepted`, `Clearinghouse Rejected`, `Code Correct Error`, `Crossover`, `ERA PAYER DENIED`, `In Appeal`, `In Process`, `Insur Sent Check to Pt`, `Insurance Accepted`, `Insurance Rejected`, `Paid in Full`, `Paid to Patient`, `Paid to Provider - Not cleared`, `Paid to Provider Wrong Address`, `Paper Claim Mailed`, `Partial Payment`, `Patient`, `Payer Contact`, `Payment Posting`, `Pending`, `Pending With Errors`, `Print HCFA`, `Provider Assistance`, `Ready to Bill - Symplisend CC`, `Ready to Submit (Electronic)`, `Ready to Submit to Symplisend`, `Requires Further Review`, `Rule Engine Error`, `Settled`, `Submitted`, `Underpayment`.

- **El nombre real en eCW es `Ready to Submit (Electronic)`**, igual que en el log. El Excel dice "- Electronic": ajustar el alias.
- **Estados sin TAT en el Excel:** 277 Finalized, 277 Rejected, 277 Review, 277 Timeout, 997 Accepted, 997 Rejected, Claim / Notes sent via Fax, Claim / Notes sent via paper, Code Correct Error, Paid to Patient, Paid to Provider Wrong Address, Print HCFA, Rule Engine Error y Underpayment. Además, `Paper Claim Mailed`, `Provider Assistance` y `Ready to Bill - Symplisend CC` sí están en el Excel.
- ⚠️ **`To Coding Team` y `To Annex AR` aparecen en los logs pero NO en el dropdown.** El parser de "Changed From: X to Y" debe incluirlos en la lista de estados conocidos aunque no salgan en la pantalla.

**2. Filtros de la lista:**
- Balance por defecto `> 0.0` → **7.141** claims. Con `>= 0` → **9.744**. Con el campo vacío → **0**. **Para el B02: `>= 0`.**
- Al abrir la pantalla, Claim Status viene en `Encounters Without Claims` (39 resultados): hay que fijar `All Claims` siempre.
- No. of Result: 20 / 30 / 40 / **50**.
- Columnas reales: COLL, CLAIM #, SERVICE DATE, PVDR, PATIENT, PAYER, STATUS, CHARGES, `PMTS/ ADJS`, ADJUSTMENT, WITHHELD, BALANCE.
- Otros controles vistos: Assigned to (All / Insurance Only / Primary / Secondary / Tertiary / Patient Only), Type (All / Professional / Institutional / Dental) y Place of Service (54 opciones).

**3. Ventana Billing Logs:**
- Pestaña activa por defecto: **Claim** (bien). Logs Generated = All.
- Hay botones **"View Status Log"** en algunas filas; no se exploraron.
- **Log Type = Claim Status del claim 65, página 1** (falta la página 2):

| Date/Time | Descripción |
|---|---|
| 02-06-2026 23:01:45 | Clearinghouse Accepted → Insurance Accepted *(salió duplicada)* |
| 02-06-2026 23:01:33 | Submitted → Clearinghouse Accepted |
| 02-06-2026 13:22:34 | Ready to Submit (Electronic) → Submitted |
| 02-06-2026 12:49:42 | To Annex AR → Ready to Submit (Electronic) |
| 02-05-2026 20:01:07 | To Coding Team → To Annex AR |
| 02-05-2026 13:03:00 | Insurance Rejected → To Coding Team |
| 02-02-2026 23:09:49 | Clearinghouse Accepted → Insurance Rejected |
| 02-02-2026 23:09:40 | Submitted → Clearinghouse Accepted |
| 02-02-2026 11:03:01 | Ready to Submit (Electronic) → Submitted |
| 02-02-2026 02:46:39 | Submitted → Ready to Submit (Electronic) |

  → **Dos ciclos de envío confirmados**:
  - Ciclo 1: Submitted el 02-02 11:03 → Clearinghouse Accepted el 02-02 23:09 → Insurance Rejected.
  - Ciclo 2: Submitted el 02-06 13:22 → Clearinghouse Accepted el 02-06 23:01 → Insurance Accepted.

  La decisión "¿primera o última?" es real. Mientras se decide: **mostrar la última y guardar la primera**.
- **Log Type = Claim Submission** del claim 65: 02-06-2026 13:22:34 (×2), 02-02-2026 11:03:03, **01-14-2026 03:02:22, 11-25-2025 02:04:20**. Las dos últimas no se ven en el log de estados; probablemente son los envíos en papel que mencionan las Billing Notes.
  - **Propuesta:** usar *Claim Submission* como fuente principal de la fecha de envío y *Claim Status* como respaldo.
  - **[Pendiente]** La redacción real de la descripción, que el probe ocultó.

**4. Tiempo:** unos 12 s por claim en la operación normal y 21,6 s con el probe (ver la sección 8).

**5. Zona horaria del navegador del bot:** UTC. Esto **no** dice en qué zona guarda eCW las horas del log. **[Pendiente]**

### 14.2 Fallas del probe que hay que corregir antes de construir

| # | Falla | Efecto | Qué hacer |
|---|---|---|---|
| F1 | `scope keys of a row: []`: no leyó los datos de las filas de la lista | Revisó **1 claim en vez de 4** (no pudo tomar los 3 de la lista). Contradice que Denials lea `claimNo` / `claimStatus` del scope | Revisar cómo lee las filas `read_all_pages` de Denials y usar ese mismo método; si es texto de celdas, leer la celda STATUS completa (atributo `title` o `textContent`) |
| F2 | No detectó el paginador de Billing Logs (`pager: ""`, `total: ""`) | Leyó **11 filas de 15**; le faltó la página 2 | Ubicar el pie de la ventana Billing Logs ("Total Counts : N", "Page x of y", Next, "No. of Results") dentro del modal; subir "No. of Results" al máximo y paginar |
| F3 | Fila duplicada (23:01:45 dos veces) | Riesgo de contar doble | Eliminar duplicados por (fecha y hora, descripción) y revisar si el selector de filas captura una fila fija o clonada |
| F4 | `logs_close: no close` | No cerró Billing Logs con su ✕ (Cancel sí funcionó) | Ubicar la ✕ del modal Billing Logs |
| F5 | La pestaña Account no cambió al hacer click (Claim siguió activa) | No se pudo comparar Claim contra Account | No es bloqueante: usar Claim |

### 14.3 Probe 2 (2026-12-16, versión `bff1324`, 2 min, 4 claims, nada cambiado en eCW) **[Probe]**

**Resuelto:**
- **Universo de claims:** con el operador de Balance vacío y el valor intacto salen **9.928** claims, en 199 páginas de 50. Es más que con `>= 0` (9.744): la diferencia son 184 claims con saldo negativo (créditos o sobrepagos). **Usar el operador vacío.**
- **Lista:** la lectura de Denials funciona y trae 50 de 50 filas con número de claim. Las filas no tienen scope de Angular, así que se leen por celdas (claim, DOS, paciente, payer, status, charges, paid, adjustment, balance). Los encabezados no coinciden, pero Denials ya lo resuelve.
- **Billing Logs se puede leer desde el scope:**
  - Las filas son `obj in listclaimBillingLogs`, con las claves `LogType`, `logDate`, `LogTime`, `UserName`, `desc`, `LogNotes`, `action`, `LogCategory` y `totalCount`, entre otras. **Leer de ahí, no del texto.**
  - "No. of Results" tiene las opciones 10, 15, 20, 25 y **30**.
  - Claim 65: **15 de 15** filas, `all_read`, sin duplicados (F2 y F3 resueltos).
- **Variantes del texto, confirmadas:**
  - `Changed from X to Y`, en minúscula y sin los dos puntos (claim 4).
  - `Changed From: to Pending`, con el estado anterior vacío. Es el estado inicial; aparece en los claims 2, 4, 7 y 65.
- **Redacción de Claim Submission (claim 7):** `Electronic Submission to <Payer>` o `Paper Submission to <Payer>`. Da el **canal** (electrónico o papel) y el payer.
- **Tiempo:** **10,8 s por claim**, leyendo todas las páginas de Claim Status y de Claim Submission. Con 9.928 claims son **unas 30 h**.
- **Rutas que eCW llama:** `claimBillingLogs.jsp`, `claimBillingLogsReport.jsp`, `getBillingCategory.jsp` y `ClaimProcessErrorController`.

**Historial completo de Claim Status del claim 65 (15 filas), para la prueba de aceptación:**

| Date/Time | De → A |
|---|---|
| 02-06-2026 23:01:45 | Clearinghouse Accepted → Insurance Accepted ← **último cambio** |
| 02-06-2026 23:01:33 | Submitted → Clearinghouse Accepted |
| 02-06-2026 13:22:34 | Ready to Submit (Electronic) → Submitted |
| 02-06-2026 12:49:42 | To Annex AR → Ready to Submit (Electronic) |
| 02-05-2026 20:01:07 | To Coding Team → To Annex AR |
| 02-05-2026 13:03:00 | Insurance Rejected → To Coding Team |
| 02-02-2026 23:09:49 | Clearinghouse Accepted → Insurance Rejected |
| 02-02-2026 23:09:40 | Submitted → Clearinghouse Accepted |
| 02-02-2026 11:03:01 | Ready to Submit (Electronic) → Submitted |
| 02-02-2026 02:46:39 | Submitted → Ready to Submit (Electronic) |
| 01-14-2026 03:02:45 | Print HCFA → Submitted |
| 01-07-2026 13:41:22 | Submitted → Print HCFA |
| 10-29-2025 12:41:44 | Pending With Errors → Submitted |
| 08-07-2025 21:00:30 | Pending → Pending With Errors |
| 08-07-2025 21:00:08 | (vacío) → Pending |

→ **Cuatro veces a Submitted:** 10-29-2025, 01-14-2026 (en papel, vía Print HCFA), 02-02-2026 y 02-06-2026. **Clearinghouse Accepted solo dos veces** (02-02 y 02-06), porque el papel no pasa por el clearinghouse.

**Resultado esperado al 12-16-2026:** estado Insurance Accepted desde el 02-06-2026 → **313 días**, TAT de 30 días, **283 días de atraso**. Último Submitted: 02-06-2026 13:22:34. Último Clearinghouse Accepted: 02-06-2026 23:01:33.

⚠️ **Las fechas de envío en papel no coinciden entre fuentes (claim 65):**
- **Claim Status:** Submitted el 10-29-2025 y el 01-14-2026.
- **Claim Submission (probe 1):** 11-25-2025 y 01-14-2026.
- **Billing Notes del claim:** "Paper claim mailed" el 11/03/2025 y el 01/15/2026.

**[Pendiente, Vignesh/Kai]** ¿Cuál cuenta como "fecha de envío" para el papel?

**Fallas que quedan:**

| # | Falla | Qué hacer |
|---|---|---|
| F6 | En los claims 2 y 4 **no existe el radio "Claim Submission"** y el probe volvió a leer las filas de Claim Status como si fueran de envío | Si el radio no existe → **el claim no tiene registros de envío**: guardar una lista vacía, **nunca** reutilizar las filas anteriores. Antes de guardar, verificar que `LogType` de cada fila coincida con el tipo pedido |
| F7 | En el claim 65, después de probar "View Status Log", la ventana Billing Logs desapareció y no se leyó Claim Submission | Quitar "View Status Log" del lector (no aporta nada). Si la ventana se cierra sola, volver a abrirla |
| F4 | La ✕ de Billing Logs sigue sin encontrarse ("1 candidate lower down"), y la ventana quedó abierta en 3 claims (Cancel del claim cerró todo y el siguiente claim abrió bien) | Usar la ✕ de `div.modal.fade.bluetheme`, o aceptar Cancel como cierre y **verificar que no quede ningún modal** antes del siguiente claim |
| F8 | **El log de Denials escribe el nombre del paciente** en la línea "first row" (es código existente, no del probe) | Quitar nombres de pacientes de los logs del lector `claimlogs` y, de paso, de Denials |

**Sigue pendiente:**
- **Zona horaria:** no hay indicio (`found: 0`). Los cambios automáticos del usuario "support" ocurren a las 23:0x y los envíos electrónicos cerca de las 11:00. Como mucho mueve el conteo en ±1 día. Se deja configurable.
