# B06 – Payer Status Inquiry Assistant · Spec de implementación (v1)

**Fuentes revisadas:**
- Video `B06 Payer Status Inquiry Assistant (only 1, no part 2).mp4` (33:49, grabado el **12/09/2026**). Revisado fotograma por fotograma en cada cambio de pantalla y cruzado con la transcripción "Part 2 of 2", cuyos tiempos coinciden con los del video. El B06 va del minuto 12:38 al 33:40.
- Transcripción "Part 1 of 2" (2 min, grabada después del flujo; Kai y Vignesh hablan de cómo debe aprender el bot).
- Diagrama `B06 Payer Status Inquiry Assistant.html`.
- `Status Code & TAT 12012026.xlsx`.
- Specs del B02 (v3, sección 14) y del B04 (v2, sección 0), y lo probado en el dashboard hasta el 17/12/2026.

**Marcas de origen:** **[Código]** repo · **[Probado]** verificado en eCW real · **[Video]** visto en pantalla · **[Transcripción]** dicho por Kai o Vignesh · **[HTML]** diagrama · **[Excel]** tabla de TAT · **[Propuesta]** decisión de diseño mía (no es requisito) · **[Pendiente]** sin confirmar.

> Esta spec **no contiene datos de pacientes** (nombres, fecha de nacimiento, número de miembro, dirección). Los claims se identifican por número de claim de eCW y por payer. Los números de claim del portal se muestran recortados (…577002).

---

## 0. Punto de partida: lo que ya existe y funciona **[Código][Probado]**

| Pieza | Para qué le sirve al B06 |
|---|---|
| Lector `claimlogs` y tabla `helixona-claim-ledger` | Por cada claim ya guarda: estado, payer, DOS, saldo, historial de Claim Status y de Claim Submission, Claim Date, Follow Up Logs y la caja "Last Updated By" |
| Pestaña **Surveillance** (B04) | Ya calcula el **último trabajo** (lo más reciente entre la última nota y el último cambio de estado) y marca **OVERDUE** contra el TAT. El disparador del B06 ("último trabajo hace más de 30 días") **es casi exactamente lo que el B04 ya entrega**. **El B06 no abre eCW para decidir qué claims revisar.** |
| Login al portal de Blue Shield | Otros bots (Intake y Remittance/B10) ya entran al portal "Provider Connection" de Blue Shield, y el dashboard tiene la caja **"BLUE SHIELD CODE"** para el código de verificación en dos pasos. **[Pendiente]** El agente debe confirmar qué módulo usar. |
| Abrir y cerrar un claim en eCW sin guardar (Cancel) | `_open_claim_popup_via_lookup`, `_close_claim_popup` |
| Interfaz con pestañas abribles y cerrables | La pestaña nueva del B06 se agrega al menú "All bots", área Claims |

**Lo nuevo del B06:**
1. Leer el **portal de Blue Shield** por claim: buscar, elegir el claim correcto del payer, leer el detalle y las líneas.
2. Armar una **propuesta de nota y de estado** para que un humano la apruebe.
3. **Escribir en eCW** (nota de Follow up y estado "Payer Contact"). Es el **primer bot de esta serie que escribe en eCW**, así que va en dos fases (sección 6).

---

## 1. Qué hace y qué NO hace

**Hace:**
- Toma los claims de Blue Shield que llevan más de 30 días sin trabajo, en los estados que Vignesh indique **[Transcripción 777–807s, 856s][HTML]**.
- Consulta su estado actual en el portal del payer, porque **solo Anthem y Medicare Part B envían ERA**; para el resto no hay estado electrónico en eCW **[Transcripción 837–871s]**.
- Si encuentra líneas denegadas (allowed = 0) **[Transcripción 1453–1469s]**, deja en eCW una nota con el resumen del pago y la razón de la denegación, y cambia el estado a **Payer Contact** **[Transcripción 1553–1685s][Video 1679s]**.
- Si encuentra un caso que no conoce, lo escala a un humano **[Transcripción Part 1]**.

**No hace** (Kai y Vignesh lo acordaron) **[Transcripción 1798–1864s]**:
- No llama, no escribe por el chat del portal y no pelea con el payer. Eso lo hacen Vignesh o su equipo.
- No decide si el payer tiene razón. Registra el dato y sugiere el siguiente paso.

---

## 2. Relación con otros bots

- **B04:** entrega la lista de claims a revisar. El B06 la filtra por payer y por estado.
- **B10a (EOB download):** usa el mismo portal, pero busca por **fecha de pago**. El B06 busca **por claim**. Comparten el login y la sesión del portal.
- **B09:** también revisa el detalle de pago en el portal (allowed contra billed). Si el B06 guarda el detalle completo por línea, el B09 lo puede reutilizar **[Propuesta]**.
- **Anthem / Blue Cross of California y Medicare Part B:** fuera del B06, porque tienen ERA en eCW **[Transcripción 837s]**.
- **Otros payers** (UHC, Cigna, UMR…): después. Cada portal es distinto **[B10a]**.

---

## 3. Flujo paso a paso

### 3.1 Qué claims revisar (en el registro, sin abrir eCW) **[Propuesta]** sobre **[Transcripción][HTML]**
- Payer = **Blue Shield of California** (como aparece en la lista de eCW).
- Estado dentro de la lista configurable. Vignesh nombró **Crossover, In Process e Insurance Accepted** ("Crossword" y "End process" en la transcripción) y dijo que hay más **[Transcripción 777–797s]**. **[Pendiente]** Lista completa.
- Último trabajo (`last_work_at` del B04) hace **más de 30 días** **[Transcripción 1030–1061s]**. **[Pendiente]** ¿30 días para todos los estados? El B04 usa el TAT de cada estado.
- Orden: los más antiguos primero, como sugirió Kai ("sort the service date… the old ones") **[Transcripción 991s]**.
- Se excluyen los claims que el B06 ya revisó en los últimos N días sin cambios **[Propuesta]**.

> En el video, Vignesh abrió el claim y miró la caja **"Last Updated By"** del panel Follow up (2026-11-03) para decir "last worked on November 3" **[Video 1022s]**. Es el mismo dato que el B04 ya guarda.

### 3.2 Entrar al portal **[Video 1073–1102s]**
- Portal **Blue Shield of California · Provider Connection**. El login es en `ping-ext.blueshieldca.com` (usuario y contraseña) **[Video]**. El código de un solo uso ya lo maneja el dashboard **[Código]**.
- Menú **Claims → Check claim status** **[Video 1098s][Transcripción 1099s]**. La página es `www.blueshieldca.com/providerwebapp/claims/claimStatus` **[Video]**.
- El submenú Claims también tiene: Claims overview, How to submit claims, Claims routing tool, DOFR simulator, Manage electronic transactions, Fee schedule, Claims issues & disputes, Policies & guidelines **[Video]**.

### 3.3 Buscar el claim **[Video 1130–1168s]**
Formulario "Check claim status", pestañas **Search** y "Other Blue plans", con la leyenda "All fields are optional":

| Bloque | Campos |
|---|---|
| Member information | Member ID/Subscriber ID/Patient number · Last name · First name · Dates (Start date, End date; "Select a date within the last 5 years") |
| Claim information | Check/EFT number · Claim/EOB number · Claim type · Claim status · Payment information con rango "$ 0.00 to $ 0.00" · Status/payment date · Start date · End date |
| Provider information | Provider · Provider tax ID · Provider NPI · Provider number |

Botones **Hide search**, **Start over** y **Search** **[Video]**.

- **En la demo** se buscó por **apellido, nombre y fecha de servicio** (Start = End = DOS) **[Video 1168s][Transcripción 1112–1130s]**. El DOS sale de la pestaña del claim en eCW **[Transcripción 1156s]**.
- Vignesh: "we can try different ways, like the ID number" **[Transcripción 1141s]**.
- **[Propuesta, a verificar]** Buscar por **"Patient number" = número de claim de eCW** (o número de cuenta) más el DOS. En el B10b, la columna "patient account number" del EOB de Blue Shield es el número de claim de eCW. Si funciona, **el bot no tiene que escribir nombres de pacientes en el portal**: menos riesgo y menos errores por nombres parecidos.
- **[Video 1168s] Dato importante:** sin filtros, la búsqueda mostró "**Showing 1–50 of 6,974 claims**" (DOS de 12/09/2021 a 12/09/2026), con el aviso "A maximum of 1,000 claims can be shown. For up to 5,000 claims, export your results", y los botones **Export (5k claims max)** y **Print**. Ver la sección 5.3.

### 3.4 Lista de resultados y cuál elegir **[Video 1177s, 1300s][Transcripción 1165–1392s]**
**Columnas:** Claim status (Last modified) · Claim number · Claim type · Dates of service · EOB (link "View EOB") · Member name · Member ID / Subscriber ID · Provider name · Claim amount billed · Claim amount paid · Patient responsibility · Check/EFT number. Por defecto se ordena por "Claim status (Last modified)", de más nuevo a más viejo **[Video]**.

**Ejemplo real** (claim 136 de eCW, DOS 08/14/2025, búsqueda "Showing 1–5 of 5 claims"):

| Estado (Last modified) | Claim number | Marca | Billed | Paid | Patient resp. |
|---|---|---|---|---|---|
| FINALIZED 11/26/2026 | …552400 | (denied) | $2,882.50 | $0.00 | $0.00 |
| FINALIZED 11/26/2026 | **…577002** | **(adjusted)** | $2,882.50 | **$60.29** | $2,464.78 |
| FINALIZED 11/25/2026 | …577001 | (adjusted) | $1,250.00 | $0.00 | $950.00 |
| FINALIZED 04/18/2026 | …773100 | (denied) | $1,250.00 | $0.00 | $0.00 |
| FINALIZED 04/16/2026 | …577000 | (denied)(adjusted) | $1,420.00 | $0.00 | $0.00 |

- **El orden de las filas con la misma fecha no es estable.** En un fotograma la fila "adjusted" del 11/26 sale primero y en otro sale primero la "denied" **[Video 1177s contra 1300s]**. El bot no debe confiar en la posición.
- **[Video] Patrón del número de claim:** …577000 → …577001 → …577002 comparten la misma base, con un sufijo que sube en cada ajuste (claims corregidos). Los "denied" del medio (…773100, …552400) tienen otra base: son reenvíos distintos.

**Regla de Vignesh** **[Transcripción 1295–1392s]**:
1. Mirar la **fecha más reciente** (Last modified).
2. Si en esa fecha hay un **denied y un adjusted**, se toma el **adjusted**. Motivo: al mandar un claim corregido, el payer niega el envío anterior y crea un claim nuevo que ajusta.
3. Si en la fecha más reciente **solo hay un denied**, se toma el **denied**.
4. Fechas distintas = envíos distintos (uno negado y otro procesado): manda el más reciente.

**[Pendiente]** Kai dijo que no lo terminó de entender y pidió revisarlo **[Transcripción 1392s]**. **[Propuesta]** Implementar exactamente esas 4 reglas y mandar a revisión humana (`AMBIGUOUS_PAYER_CLAIM`) cualquier caso que no encaje: por ejemplo, dos "adjusted" en la misma fecha o claims de otro DOS.

### 3.5 Detalle del claim elegido **[Video 1233–1580s]**
URL `…/providerwebapp/claims/claimDetails`. Encabezado: "Claim …577002 (adjusted) · Finalized 11/26/2026 · Information is valid and up to date as of 11/26/2026 at 10:53 p.m." Debajo: "Medical | Finalized | View EOB" y "Possible next steps: Attach supporting documents · Resolve claim issue or dispute" **[Video]**.

| Sección | Campos (ejemplo del claim 136) |
|---|---|
| Member information | **No guardar** (datos del paciente) |
| Claim | Dates of service 08/14/2025–08/14/2025 · **Claim received 11/21/2025** · Provider HELIXONA INC · **Amount billed $2,882.50** · **Allowed amount $655.56** · **Patient responsibility $2,464.78** · **Amount paid $60.29** · enlace "Full view" |
| Payment details | Check/EFT number · **Check/EFT date 11/26/2026** · Check/EFT status "Check Number Assigned" · Check/EFT amount $60.29 · Payee name/address (**no guardar**: aquí el pago fue al paciente) |
| Uploaded documents (1) · Claim history | No se exploraron **[Pendiente]** |
| **Líneas** (tabla) | Line # · Dates of service · Place of service · Units · Procedure code · Modifier · Amount billed · **Allowed amount** · Deductible · Copay · Co-Insurance · Amount paid |
| **Claim message** | Texto libre. En el ejemplo: "YOUR CONTRACTUAL ADJUSTMENT IS $357.43.", un párrafo informativo sobre el proceso de disputa (que **incluye el nombre del paciente** como beneficiario del pago) y "THIS IS AN ADJUSTED PAYMENT FOR A PREVIOUSLY PROCESSED CLAIM." |
| **Claim notes** | Por línea: "**LINE 14** — THIS PROCEDURE IS INCLUDED WITH PAYMENT FOR ANOTHER PROCEDURE PERFORMED ON THE SAME DAY." |

**Líneas del claim 136 (las 14) [Video 1418–1480s]:**

| # | Código | Units | Billed | Allowed | Deductible | Copay | Co-Ins | Paid |
|---|---|---|---|---|---|---|---|---|
| 1 | 96365 | 1 | 325.00 | 67.81 | 67.81 | 0 | 0 | 0 |
| 2 | J3490 | 1 | 900.00 | 266.23 | 266.23 | 0 | 0 | 0 |
| 3 | J3490 | 1 | 40.00 | 16.00 | 16.00 | 0 | 0 | 0 |
| 4 | J0612 | 1 | 27.50 | 0.04 | 0.04 | 0 | 0 | 0 |
| 5 | 96375 | 5 | 575.00 | 107.70 | 107.70 | 0 | 0 | 0 |
| 6 | J0640 | 1 | 100.00 | 5.77 | 5.77 | 0 | 0 | 0 |
| 7 | J3475 | 1 | 20.00 | 0.73 | 0.73 | 0 | 0 | 0 |
| 8 | J1955 | 1 | 70.00 | 24.75 | 24.75 | 0 | 0 | 0 |
| 9 | J3490 | 1 | 125.00 | 50.00 | 45.93 | 0 | 2.04 | 2.03 |
| 10 | J3415 | 2 | 40.00 | 27.78 | 0 | 0 | 13.89 | 13.89 |
| 11 | 96368 | 1 | 185.00 | 17.79 | 0 | 0 | 8.90 | 8.89 |
| 12 | 96367 | 1 | 225.00 | 30.96 | 0 | 0 | 15.48 | 15.48 |
| 13 | J3490 | 1 | 100.00 | 40.00 | 0 | 0 | 20.00 | 20.00 |
| **14** | **96374** | 1 | 150.00 | **0.00** | 0 | 0 | 0 | 0 |

Totales que cuadran: deducible 534.96 · coaseguro 60.31 · pagado **60.29** (= Amount paid). Billed 2,882.50 − pagado 60.29 − ajuste contractual 357.43 = **2,464.78** (= Patient responsibility). El bot puede usar este cuadre como control de lectura completa **[Propuesta]**.

- **Allowed 0 = línea denegada** (Vignesh lo confirmó) **[Transcripción 1453–1510s]**. Una línea con allowed de centavos (la 4, $0.04) **no** está denegada.
- El número de línea 14 es un enlace que lleva a las "Claim notes" de esa línea **[Video]**.

### 3.6 Propuesta de nota y de estado **[Transcripción 1553–1685s][Video 1679s]**
Vignesh pidió que la nota incluya:
1. Fecha de procesado (11/26/2026).
2. Total allowed ($655.56).
3. Monto pagado ($60.29).
4. Total deducible, copago y coaseguro.
5. Cada código denegado con la razón **copiada tal cual** del portal ("96374 is denied for this particular reason").
6. "Please look into it": pedido al equipo de billing.

**Plantilla [Propuesta]** (en inglés, porque el equipo trabaja en inglés):
```
[B06 · Blue Shield · claim …577002 · processed 11/26/2026]
Allowed $655.56 · Paid $60.29 · Deductible $534.96 · Copay $0.00 · Coinsurance $60.31
Denied: line 14 · 96374 · "THIS PROCEDURE IS INCLUDED WITH PAYMENT FOR ANOTHER PROCEDURE PERFORMED ON THE SAME DAY."
Please look into it — billing team. (B06 bot, <fecha>)
```
- La primera línea, entre corchetes, es la **marca de idempotencia** (sección 6.2).
- **No copiar el "Claim message" entero**, porque puede traer el nombre del paciente. Solo las "Claim notes" por línea y, si se decide, la línea del ajuste contractual.
- **Estado propuesto: `Payer Contact`.** Así aparece en el dropdown de eCW **[Video 1679s]**; el "Pay contact" del HTML era un error de transcripción. TAT de 5 días hábiles **[Excel]**.

### 3.7 Escribir en eCW (solo en la Fase B) **[Video 1022s, 1671–1679s]**
- **Nota:** campo **Notes** del panel derecho **Follow up** de la ventana del claim **[Transcripción 1651–1665s][Video]**.
- **Estado:** dropdown **Claim Status** del encabezado de la misma ventana. En el video Vignesh lo cambió de "Insurance Accepted" a "Payer Contact" **[Video 1679s]**.
- **[Pendiente]** El video **no muestra cómo se guarda**. Lo probable es el botón **OK** de la ventana del claim, que hoy está prohibido para todos los bots. Hay que confirmar en un probe de solo lectura qué botón guarda y si la nota se agrega como fila nueva en Follow Up Logs.

---

## 4. Reglas

| Caso | Resultado |
|---|---|
| Hay líneas con allowed 0 | Propuesta: nota con resumen y razones + estado **Payer Contact** |
| Ninguna línea con allowed 0 y el claim está pagado | **[Pendiente]** No se mostró. **[Propuesta]** Nota informativa (procesado, allowed, pagado, responsabilidad del paciente), **sin** cambiar el estado, y marca "revisar posting" (relación con B10) |
| Pago parcial | **[Pendiente]** No se mostró. **[Propuesta]** Escalar a revisión humana |
| Claim solo "denied" en la fecha más reciente | Propuesta: nota con la razón de la denegación + Payer Contact **[Propuesta]** |
| En proceso / pendiente en el portal | **[Propuesta]** Nota informativa sin cambio de estado, y volver a revisar en N días |
| No se encontró el claim en el portal | `NOT_FOUND_IN_PORTAL` → humano |
| Caso que no encaja (varios adjusted, DOS distinto, códigos raros) | `NEEDS_HUMAN` → humano **[Transcripción Part 1]** |

**Aprendizaje (Part 1)** **[Transcripción]**: Vignesh propuso que el equipo pueda escribir en el bot, por claim, qué había que hacer, para que el bot lo use después sin reuniones. **[Propuesta]** En la pestaña del B06, un campo "Resolución" por claim revisado por un humano, guardado en la tabla. Más adelante sirve para escribir reglas nuevas. No es parte de la primera entrega.

---

## 5. Arquitectura **[Propuesta]**

### 5.1 Rol y datos
- Rol nuevo `payerstatus` con su cola, porque usa otro sitio (el portal) y otra sesión del navegador. **[Pendiente]** Si el agente prefiere reutilizar el rol que ya maneja el portal de Blue Shield, que lo diga.
- Tabla `helixona-payer-status`, con un registro por claim y revisión:
  - `claim_id` y fecha de revisión.
  - El payer claim elegido y la regla que lo eligió.
  - Las demás filas encontradas (solo número, marca, fecha y montos).
  - El detalle: fechas, allowed, pagado, deducible, copago, coaseguro y líneas.
  - Las claim notes por línea.
  - La propuesta (nota y estado), el estado de aprobación (pendiente / aprobada / rechazada / escrita / error) y quién aprobó.
  - El registro de auditoría de la escritura.
- Nada de nombres, número de miembro ni dirección: no se leen o se descartan al leer.

### 5.2 Pestaña nueva "Payer Status" (área Claims)
- Lista de claims revisados con: claim de eCW, payer, DOS, payer claim elegido, fecha de procesado, allowed, pagado, líneas denegadas, la **nota propuesta** completa y el **estado propuesto**.
- Botones por fila: **Aprobar**, **Rechazar** y **Editar nota**. En la Fase A, "Aprobar" solo cambia el estado de aprobación; **no escribe en eCW**.
- Filtros: "para revisar", "aprobados", "escritos", "necesita humano". CSV.
- Tarea "B06 · Read only these claims" para probar con claims puntuales, igual que el B02 y el B04.

### 5.3 Atajo posible: exportar del portal **[Propuesta, a verificar]**
El portal permite **exportar hasta 5.000 claims** de una búsqueda **[Video 1168s]**. Si la exportación trae el número de claim, la marca (adjusted/denied), la fecha, billed, paid y patient responsibility, **una sola exportación por noche** daría el estado del payer de todos los claims de Blue Shield. Así el bot solo abriría el detalle de los que tienen algo que revisar.
⚠️ El archivo exportado trae datos de pacientes: se procesa en memoria o se borra apenas se lee, y nunca se guarda tal cual.

### 5.4 Volumen y tiempo **[Pendiente medir]**
- Blue Shield es entre el 30 y el 40 % de los claims **[B10]**. De unos 7.262 abiertos, serían entre 2.200 y 2.900. Los atrasados de Blue Shield serán una parte de eso.
- Por claim: búsqueda, lista, detalle y líneas. Estimación de 20 a 40 s **[Propuesta]**. Se mide en el probe.
- **Presupuesto por noche configurable** (por ejemplo, 150 claims), los más antiguos primero.
- El portal y eCW son sitios distintos, así que el B06 podría correr en paralelo con el lector `claimlogs`. **[Pendiente]** Confirmar que el usuario del portal aguanta corridas largas y si hay límite de consultas.

---

## 6. Dos fases (el B06 escribe en eCW)

### 6.1 Fase A: solo lectura (primera entrega)
- El bot consulta el portal y **propone**. No abre la ventana del claim en eCW para escribir; solo lee lo que ya tiene el registro.
- Un humano (Vignesh o Carlos) revisa las propuestas en la pestaña "Payer Status" durante **al menos 2 semanas** o N claims **[Propuesta]**, y marca cada una como correcta o incorrecta. Así se mide la precisión antes de escribir.

### 6.2 Fase B: escritura, **solo con aprobación explícita del cliente**
- Escribe **solo propuestas aprobadas**, una por una.
- **Idempotente:** antes de escribir, lee Follow Up Logs. Si ya existe una nota con la misma marca `[B06 · <payer> · claim <n> · processed <fecha>]`, **no escribe otra**.
- Pasos:
  1. Abrir el claim.
  2. Verificar que el estado actual sea el mismo que cuando se armó la propuesta. Si cambió, se cancela y vuelve a revisión.
  3. Escribir la nota en Follow up → Notes.
  4. Poner el Claim Status en "Payer Contact".
  5. Guardar con el botón confirmado en el probe.
  6. Volver a leer Follow Up Logs y Billing Logs para confirmar que quedó la nota y el cambio de estado.
  7. Registrar la auditoría: quién aprobó, cuándo se escribió y el resultado.
- **Nunca** F6, F7 ni F8. **OK solo** en el paso 5 de una escritura aprobada.
- Interruptor global "B06 writing: on/off" en la configuración, **apagado por defecto**.

---

## 7. Excepciones
`NOT_FOUND_IN_PORTAL`, `AMBIGUOUS_PAYER_CLAIM`, `NEEDS_HUMAN`, `PORTAL_LOGIN_FAILED` (incluye "esperando código de Blue Shield"), `READ_INCOMPLETE` (por ejemplo, la suma de líneas no cuadra con el total), `STATUS_CHANGED_SINCE_PROPOSAL`, `WRITE_FAILED`, `WRITE_NOT_CONFIRMED`. Una corrida nunca se detiene por un claim.

---

## 8. Contradicciones y dudas entre fuentes
1. **"Pay contact" (HTML) frente a "Payer Contact" (eCW):** se usa **Payer Contact** **[Video]**.
2. **Último trabajo:** Kai dijo "billing logs or the logs", pero la fecha que se leyó en el video es la de la caja "Last Updated By" **[Video]**. El B04 ya combina ambas.
3. **"30 días":** es la regla del B06, mientras que el B04 usa el TAT de cada estado. ¿Se mantienen los 30 días o se usa el OVERDUE del B04?
4. **Fecha de servicio dicha como "August 14th of 2015":** en pantalla es **08/14/2025**.
5. **"Payment was issued to <paciente>":** en este claim el cheque fue al paciente (Blue Shield fuera de red). No afecta al B06, pero sí al B10 (posting del cheque cuando el paciente lo traiga).

---

## 9. Preguntas para Kai / Vignesh
1. Lista completa de **estados** que se revisan en el portal (además de Crossover, In Process e Insurance Accepted).
2. ¿30 días para todos, o el TAT de cada estado (B04)?
3. Regla de "adjusted contra denied": ¿la confirman tal como está en 3.4? ¿Qué pasa con dos adjusted en la misma fecha?
4. ¿Qué nota y qué estado si el claim está **pagado completo** sin líneas denegadas? ¿Y si está en proceso?
5. ¿Quién aprueba las propuestas en la Fase A, y cuántas o cuánto tiempo antes de pasar a la Fase B?
6. ¿Se puede escribir en eCW con el mismo usuario de los bots, o hace falta un usuario propio del bot (para la auditoría en Follow Up Logs)?
7. Además de Blue Shield, ¿qué payers siguen y en qué orden?

---

## 10. Verificar con un probe de solo lectura
1. Login al portal con el módulo existente; si pide código, usar la caja del dashboard.
2. Búsqueda por **Patient number = número de claim de eCW** (o número de cuenta) + DOS. Si no funciona, por apellido, nombre y DOS, **sin escribir nombres en el log**.
3. Selectores de la lista: columnas, marca (adjusted/denied), fecha "Last modified" y la paginación (50 por página).
4. Detalle: los campos de la tabla de la sección 3.5, la tabla de líneas, "Claim message" y "Claim notes".
5. Si existe **Export** y qué columnas trae, **sin guardar el archivo** (o leerlo y borrarlo; nada en el journal).
6. Tiempo por claim.
7. En eCW, **solo mirar** el panel Follow up de un claim: el selector del campo Notes y del dropdown Claim Status, y **qué botón guarda**. **No escribir nada.**
8. Claims del probe: el **136** (el del video) y 3 o 4 claims de Blue Shield marcados OVERDUE en la pestaña Surveillance.

---

## 11. Datos de prueba de aceptación **[Video]** (al 12/09/2026)
- **Claim 136** de eCW · Blue Shield of California · DOS 08/14/2025 · Claim Date 08/21/2025 · estado Insurance Accepted · cargos $2,882.50 · Last Updated By 2026-11-03 13:36:09 · Billing Notes "DOS - Paper claim mailed to Payer on 11/17/2025".
- Portal: 5 claims para ese DOS (tabla 3.4). Claim elegido: **…577002 (adjusted)**, FINALIZED 11/26/2026.
- Detalle: allowed $655.56 · pagado $60.29 · patient responsibility $2,464.78 · ajuste contractual $357.43 · recibido 11/21/2025 · check del 11/26/2026.
- Línea denegada: **14 · 96374 · allowed $0.00**, con la nota "THIS PROCEDURE IS INCLUDED WITH PAYMENT FOR ANOTHER PROCEDURE PERFORMED ON THE SAME DAY."
- Resultado esperado: propuesta de nota con allowed 655.56, pagado 60.29, deducible 534.96, copago 0, coaseguro 60.31, línea 14 denegada con su razón, y estado propuesto **Payer Contact**.
- ⚠️ El portal puede haber cambiado desde el 12/09/2026. En el probe hay que volver a calcular lo esperado con lo que muestre ese día. El claim 136 ya está leído en `helixona-claim-ledger` (fue uno de los 43 READ_ERROR de la primera tanda, ya corregidos).

---

## 12. Fuera de alcance (lista de deseos)
- **B06.5 · chat con el payer:** el portal tiene un chat "Conversation" con las opciones Claims, Eligibility & Benefits y Something Else **[Video 1956s]**. Vignesh: "we definitely need to have it", solo para preguntas básicas; hoy tarda horas **[Transcripción 1950–1988s]**.
- Averiguar con qué línea se "agrupó" la línea denegada (hoy se llama al payer).
- Pelear denegaciones incorrectas o pedir reprocesamiento.
- Vignesh calcula que del 50 al 60 % de los ~600 claims trabajados en una semana se podrían haber resuelto así **[Transcripción 2003–2016s]**. No quedó claro qué mide ese porcentaje **[Pendiente]**.
