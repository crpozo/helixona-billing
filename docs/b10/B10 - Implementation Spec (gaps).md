# B10 – Remittance-to-Bank-to-eCW Reconciliation · Spec de lo que falta (v1)

**Fuentes:**
- Diagramas `B10 Remittance to Bank to eCW Reconciliation - v2.html`, `B10a Payer EOB Download and EOB-Ready Check.html`, `B10b Manual Posting in eCW.html`, `B10c Multiple Claim Workflow.html` y `B10d Claim Adjustment Supplemental Submission.html`.
- Las transcripciones de esos flujos y la de la reunión semanal del B10.
- Lo que se vio en el dashboard el 2026-12-17, en solo lectura.
- No se usa `Old files/`.

**Marcas de origen:** **[Dashboard]** visto en el dashboard · **[Código]** según el agente · **[Probado]** corrido contra el sistema real · **[HTML]** diagrama · **[Transcripción]** dicho en las grabaciones · **[Propuesta]** decisión de diseño, no requisito · **[Pendiente]** sin confirmar.

> Esta spec no contiene datos de pacientes. Los montos y números de claim de los ejemplos salen de las grabaciones y se usan solo como datos de prueba.

---

## 0. Punto de partida: lo que ya existe **[Dashboard]**

El B10 **no empieza de cero**. Dos bots del dashboard ya hacen buena parte del trabajo, **solo para Blue Shield**.

### 0.1 Pestaña "Remittance" = "Check reconciliation" (rol `eob`), solo lectura
- **Qué hace:** compara cada cheque de Blue Shield en cuatro fuentes:
  - El portal de Blue Shield.
  - La copia escaneada en SharePoint.
  - El *Insurance Check Tracker* de Karina.
  - eCW (búsqueda en Payments).

  Además cuenta los 835 (ERA) sin registrar en eCW → Billing → ERA.
- **Última corrida completa (12-16): 2.439 cheques.** 1.050 necesitan atención:

  | Tarjeta | Cheques |
  |---|---|
  | Cobrados y no registrados en eCW | 684 |
  | Ingresados sin postear | 113 |
  | Sin copia del cheque | 130 |
  | En el tracker, sin escaneo | 179 |
  | Montos distintos | 92 |
  | Posible error de lectura | 16 |
  | Posteados y coinciden | 889 |
  | Todavía no cobrados | 436 |
  | De otro payer (no Blue Shield) | 921 |
  | eCW sin consultar | 81 |
  | **835 en eCW sin postear** | 158 |
  | En el tracker | 1.606 |
  | Cobrados por el paciente | 28 |
  | Desaparecidos (pedir reemisión, más de 45 días) | 17 |
  | Escaneos sin leer | 689 |

- **Tareas:** Reconcile all checks (~141 min), Refresh the 835s only, Look up the unchecked in eCW, Compare again (sin lecturas nuevas), Test one check.

### 0.2 Pestaña "Posting" = "Payment posting" (rol `posting`, "Posting Bot — B10"), solo Blue Shield
- **Corrida diaria (solo lectura):**
  - Recorre Blue Shield y guarda cada EOB nuevo, y también el de cada cheque depositado que todavía no lo tiene.
  - Vuelve a preguntar el estado de los cheques sin cobrar.
  - Lee los escaneos y el tracker, busca los cheques en eCW y refresca la lista de pagos listos.
- **Tarjetas:**

  | Tarjeta | Cantidad | Nota |
  |---|---|---|
  | Por trabajar | 317 | |
  | Listos para postear | 19 | $6.477,02 |
  | Sin EOB | 186 | |
  | Necesitan una persona | 111 | |
  | Retenidos | 1 | |
  | **EOB de $0** | 0 | "no check · steps to define" |
  | Esperando el depósito | 500 | |
  | **Otros payers** | 236 | "EOB in the scan · by hand for now" |

- **Tareas:**
  - Sign in to SharePoint (una vez).
  - **Dry run: 1 payment in eCW:** llena el popup Single Ins Payment, toma captura y cancela.
  - **"Post 1 payment in eCW — WRITES TO eCW":** toma un cheque READY, guarda el pago, adjunta el EOB, escribe Allowed / Deduct / CoPay / Paid en cada línea CPT, confirma y relee el pago. Es correcto solo si **Unposted = 0**.

### 0.3 Piezas compartidas de otros bots **[Probado]**
- **Registro `claimlogs`** (`helixona-claim-ledger`): todos los claims de eCW, con su estado, payer, DOS, saldo e historial de estados.
- **Lector del portal de Blue Shield del B06:** detalle del claim y sus líneas.
- **Interfaz de pestañas** con el menú "All bots" (áreas Claims y Payments).
- **Login a eCW:** reintento y detección de sesión ya corregidos.

> **[Pendiente]** Que el agente confirme en el código lo que hacen hoy Remittance y Posting frente a la lista de la sección 1 (fase 0 del mensaje de arranque).

---

## 1. Lo que falta: resumen y orden propuesto

| # | Falta | Lee / escribe | Riesgo | Orden |
|---|---|---|---|---|
| G1 | EOB/PRA de **UHC** (descarga y chequeo "listo para postear") | Solo lectura | Bajo | 1 |
| G7 | **ERA 835** de Anthem y Medicare: lista de alerta (fase A); E-post (fase B) | Lectura, después escritura | Bajo → medio | 2 (alerta) |
| G8 | **Comparación con el banco** (mes de eCW contra estado de cuenta) | Solo lectura | Bajo | 3 |
| G2 | Posteo de **EOB de $0** | Escribe en eCW | Medio | 4 |
| G6 | **Estado del claim** después de postear | Escribe en eCW | Medio | 5 |
| G4 | **Un cheque, varios claims** (Add insurance payment) | Escribe en eCW | Alto | 6 |
| G5 | **Pago ajustado o suplementario** (reversa REV) | Escribe en eCW | **Muy alto** | 7 |
| G3 | **Otros payers** (Cigna, UMR, pequeños): EOB dentro del escaneo | Escribe en eCW y mueve archivos | Alto | 8 |

**Reglas para todo lo que escribe [Propuesta]:**
1. **Interruptor apagado por defecto**, uno por flujo (G2, G6, G4, G5, G3, G7-B).
2. **Prueba en seco primero:** llena todo, toma captura y cancela. Sin aprobación, nunca hay escritura real.
3. **Aprobación por ítem:** una persona marca "Aprobar" en la pestaña. El bot escribe solo los aprobados.
4. **Idempotencia:** antes de postear, buscar en eCW el número de cheque (o el número de EOB, si es $0). Si ya existe un pago con ese número para ese claim, no postear y marcar "ya posteado".
5. **Verificación:** releer y confirmar **Unposted = 0**. Si no da, no seguir con el siguiente ítem y marcarlo "necesita una persona".
6. **Registro de auditoría:** quién aprobó, qué se escribió, cuándo y el resultado de la relectura.
7. **Sin datos de pacientes** en el journal.

---

## 2. G1 · EOB/PRA de UHC (solo lectura)

**Qué existe:** nada para UHC. Posting y Remittance solo trabajan con Blue Shield **[Dashboard]**.

**Flujo** **[HTML B10a][Transcripción B10a]**:
1. **Login** al portal de UHC.
   - La verificación es **una llamada telefónica automática** y después no se pide de nuevo por 30 días **[HTML]**.
   - **[Pendiente]** Cómo la resuelve el bot. Se habló de verlo con Carlos. Hay que confirmar si el perfil persistente del navegador mantiene los 30 días.
2. En la página de inicio: desplegable **"Claims and Payments" → "Search PRA"**. La PRA (*provider remittance advice*) es el EOB de UHC **[Transcripción]**.
3. **Buscar por fecha de pago**, no por fecha de servicio, con una ventana amplia para no perder ninguna. También se puede buscar por número de pago **[HTML]**.
4. En cada resultado: **View PRA** **[HTML]**.
5. **Número de cheque:**
   - **Monto mayor que $0:** el número viene impreso dentro de la PRA, **con letras al inicio**. Se guardan solo los dígitos **[Transcripción]**.
   - **Monto $0:** no hay cheque. Se usa **la primera parte del número de transacción, hasta el primer espacio** **[HTML]**.
6. **Guardar la PRA** con ese número como nombre, en la misma carpeta que usa Posting para los EOB de Blue Shield. **[Pendiente]** Cuál es esa carpeta ("shared drive").
7. **Chequeo "listo para postear"**, con la misma regla que Blue Shield:
   - PRA de $0 → listo de inmediato.
   - PRA con monto → espera a que el número esté en la **columna E** del tracker (cheque depositado). La comparación con el tracker se hace **solo con los dígitos**.

**Volumen:** de 5 a 10 claims por semana **[HTML]**.

**Datos de aceptación:** ninguno con números en las grabaciones. Se toman en el probe.

**[Pendiente]:**
- Dónde llegan los cheques de UHC: ¿al paciente o por correo?
- Cómo se resuelve la llamada de verificación.
- La carpeta de destino.
- Si el nombre del archivo guardado también va sin las letras.

---

## 3. G7 · ERA 835 de Anthem y Medicare

**Qué existe:** Remittance cuenta **158 "835 en eCW sin postear"** **[Dashboard]**. Nadie los postea automáticamente.

**Flujo actual, manual** **[HTML B10 v2]**:
1. eCW → Billing → **ERA**.
2. Abrir el ERA y confirmar el pago. "ACH" significa que el dinero ya está en el banco.
3. Seleccionar el ERA → **E-post**. eCW muestra cuántos claims se postearon.

Según Vignesh, por este camino "no hay problemas" **[Transcripción]**.

**Fase A (solo lectura) [Propuesta]:**
- Una lista en Posting (o una tarjeta en Remittance) con **cada 835 sin postear**: payer, fecha, monto, número de claims y antigüedad.
- Alerta cuando tenga más de N días (configurable).

**Fase B (escribe, con aprobación):** E-post de un ERA aprobado, relectura del número de claims posteados y registro de auditoría.

**[Pendiente]:**
- ¿Hay que revisar los ERA todos los días? Vignesh dijo las dos cosas.
- ¿Por qué hay 158 sin postear si el camino "funciona"? Puede que nadie los esté posteando.

---

## 4. G8 · Comparación con el banco (solo lectura)

**Qué existe:** nada. Remittance compara cheques contra el tracker y eCW, **no contra el banco** **[Dashboard]**.

**Lo pedido:** que el total posteado en eCW en un mes (por ejemplo, octubre) coincida con el estado de cuenta del banco. Hoy están "completamente distintos" **[HTML B10 v2][Transcripción]**.

**[Propuesta]:**
- **Por mes:** suma de pagos de seguros posteados en eCW (cheques + ACH/ERA) contra los depósitos de seguros del estado de cuenta.
- **Por línea:** cada depósito del banco se busca como cheque (por monto y fecha, con el tracker) o como ACH (por monto y fecha, con los ERA).
- **Salida:** pestaña o sección "Bank" con la diferencia del mes y la lista de partidas sin pareja.

**[Pendiente], bloqueante:**
- De dónde sale el estado de cuenta (export CSV del banco, acceso al portal del banco, alguien que lo sube) y quién lo entrega.
- Quién resuelve las diferencias y cada cuánto.

---

## 5. G2 · Posteo de EOB de $0 (escribe en eCW)

**Qué existe:** la tarjeta "$0 EOBs" de Posting está en 0, con la nota "no check · steps to define" **[Dashboard]**.

**Regla:** un EOB de $0 (deducible o denegación) **se postea de inmediato**, sin esperar el tracker, porque no hay cheque **[HTML B10a]**. Las denegaciones y los pagos de $0 también se postean **[HTML B10 v2]**.

**Pasos** **[HTML B10b]**:
1. Igual que un pago normal: Single insurance payment → número de claim → Get insurance → Facility.
2. **Type = "Non-payment data"**.
3. **Check amount = 0**.
4. **Campo Check number = número de EOB**:
   - Blue Shield: el número de EOB.
   - UHC: la primera parte del número de transacción.
5. **Received, check, EOB y deposit date = la misma fecha**, porque no hay cheque.
6. **Payment advisory:** adjuntar el EOB y **registrar la denegación**.
7. Go (F3) → número de claim → líneas → Post payment.

**[Pendiente]:**
- Cómo se registra la denegación en Payment advisory (¿códigos de razón y observación?). No se mostró.
- Qué fecha se usa: ¿la del EOB?

**Prueba de aceptación:** la toma el probe de un EOB de $0 real de Blue Shield.

---

## 6. G6 · Estado del claim después de postear (escribe en eCW)

**Qué existe:** "Post 1 payment" no menciona el cambio de estado **[Dashboard]**. Vignesh dijo que este paso también va en el posteo de un solo claim y que **se le pasó** en esa grabación **[HTML B10c]**.

**Regla, por claim** **[HTML B10c]**:
| Condición | Estado |
|---|---|
| Al menos una línea denegada | **ERA PAYER DENIED** |
| Sin denegaciones, pero con monto en deductible, coinsurance o copay en la fila "total payment posted to claim" | **Patient** |
| Sin denegaciones y sin monto del paciente | **Paid in Full** |

Siempre uno de los tres.

**[Pendiente]:** si "Patient" lo pone eCW solo o hay que elegirlo; Vignesh dijo las dos cosas.

---

## 7. G4 · Un cheque, varios claims (escribe en eCW)

**Qué existe:** "Post 1 payment" usa **Single insurance payment**. No se vio el flujo "Add insurance payment" **[Dashboard]**.

**Pasos** **[HTML B10c]**:
1. Billing → Payments → **Add insurance payment (F3)**.
2. Aparece el buscador de seguros: buscar por nombre del payer. Hay varias entradas con el mismo payer ID; **cualquiera sirve**.
3. Facility → la clínica. **Type = Check**. Número de cheque y monto total del EOB.
4. **Fechas:**
   - Check y EOB: la misma, la del EOB.
   - Deposit: del tracker.
   - Received: en la demo fue "hoy", y en el flujo de un claim sale del tracker **[Pendiente]**.
5. **Payment advisory**, **un claim a la vez**. Para UHC, el número de claim es el **Patient Control Number**.
6. Subir el EOB una vez (Scan → Add → **OK**, no Next) y Go.
7. Por cada línea del EOB: Allowed, Deductible, Coinsurance o Copay, Paid. El ajuste se calcula solo.
   - **Línea denegada:** allowed 0 y paid 0, más el código de razón **16**, escrito **PI16** en la columna de código de esa fila. eCW no tiene columna de denegación **[HTML B10c]**. **[Pendiente]** El clic exacto para elegir el código.
   - **UHC:** copay y coinsurance vienen en una sola columna. **PR2 = coinsurance, PR3 = copay**.
8. **Save and Next**, y el siguiente claim con **Add claim (F2)** o escribiendo su número.
9. **El balance de Payment advisory (cheque − posteado) debe llegar a 0.** Si no, se revisa cada línea contra el EOB.
10. **Estado de cada claim** según la sección 6. OK al final.

**Datos de aceptación** **[HTML B10c]**: un EOB de UHC con **3 claims**. En la demo quedó un saldo pequeño por un monto mal escrito en el tercer claim y se corrigió. Los montos exactos no quedaron en la grabación. **[Pendiente]** Tomarlos en el probe.

---

## 8. G5 · Pago ajustado o suplementario (escribe en eCW, el de más riesgo)

**Cuándo pasa:** se reenvió un claim corregido y el payer emite **un pago nuevo para el mismo claim**. El EOB muestra todas las líneas como pagadas otra vez, pero el cheque es menor **[HTML B10d]**.

**Pasos** **[HTML B10d]**:
1. Billing → Payments → **Single insurance payment** → mismo número de claim → Get insurance → Facility → **Type = Check**.
2. **Check number = el nuevo** (del tracker). **Amount = el monto del cheque ajustado**, no el total del EOB.
3. Payment advisory: adjuntar el EOB → OK → Go.
4. **Postear todas las líneas del EOB otra vez.**
5. **Si Unposted queda negativo:**
   - Ir a Billing → Claims → abrir el claim → **sección CPT → Add → "REV" → "Insurance payment reversal"** → OK.
   - En esa fila REV, poner el **monto negativo de Unposted**. **[Pendiente]** El nombre del campo (se oyó "bid amount").
6. Volver al pago (Billing → Payments) → Payment advisory → Go → en la fila nueva de reversa, **el mismo monto negativo** → Post payment.
7. **Listo cuando Unposted = 0** y el saldo del claim es correcto.

**Datos de aceptación** **[HTML B10d]**: cheque ajustado **$30,77**, líneas del EOB **$770,13**, reversa **−$739,36** (770,13 − 30,77).

**[Pendiente]:**
- Cómo reconoce el bot que un pago es ajustado. Propuesta: el claim ya tiene un pago del mismo payer y llega un cheque nuevo para ese mismo claim.
- Si aplica solo a Blue Shield.
- Si cambia cuando el primer pago cubrió varios claims.

**[Propuesta]:**
- Hasta que se valide con varios casos reales, este flujo termina en **"necesita una persona"** con los montos calculados (reversa sugerida). **No escribe.**
- Solo después pasa a escritura con aprobación.

---

## 9. G3 · Otros payers: Cigna, UMR y pequeños (escribe en eCW y mueve archivos)

**Qué existe:** Posting los muestra como "236 other payers · EOB in the scan · by hand for now" **[Dashboard]**.

**Flujo** **[HTML B10a]**:
1. Karina escanea la carta completa (cheque + EOB), deposita el cheque y lo anota en el tracker. Sube el PDF a OneDrive o SharePoint: **Checks → Unposted checks → mes del depósito**, con el número de cheque como nombre.
2. Un archivo en Unposted significa que el cheque **ya está depositado**; el tracker lo confirma.
3. **El payer se lee del logo o del nombre dentro del PDF.**
4. Del PDF se leen el número de cheque, el claim (número de cuenta del paciente) y las líneas → posteo como el de Blue Shield (Single, o Add si son varios claims).
5. **Después de postear: mover el archivo de Unposted a Posted checks.**

**Riesgos:**
- Leer el PDF (OCR) con montos exactos.
- Mover archivos, que **también es escribir**.
- Los PDF anteriores a septiembre están combinados (hasta 74 páginas). El equipo de Vignesh iba a separarlos **[HTML]**. **[Pendiente]** ¿Ya lo hizo?

**[Propuesta]:**
- **Fase A:** leer el PDF y armar la propuesta de posteo en una pestaña, para aprobar.
- **Fase B:** postear lo aprobado y mover el archivo **solo si** la relectura dio Unposted = 0.

---

## 10. Preguntas para Kai, Vignesh, Karina y Carlos
1. **UHC:** ¿cómo atiende el bot la llamada de verificación? ¿Dónde llegan los cheques de UHC? ¿En qué carpeta se guardan los EOB y las PRA?
2. **ERA:** ¿hay que revisarlos a diario? ¿Por qué hay 158 sin postear? ¿Se aprueba que el bot haga E-post?
3. **Banco:** ¿de dónde sale el estado de cuenta y quién lo entrega? ¿Quién resuelve las diferencias?
4. **$0:** ¿cómo se registra la denegación en Payment advisory? ¿Qué fecha se usa?
5. **Estado del claim:** ¿"Patient" lo pone eCW solo?
6. **Varios claims:** ¿la fecha de recepción es "hoy" o la del tracker? ¿Cuál es el clic exacto para elegir PI16? ¿Hay reglas para EOB de otros payers?
7. **Ajustados:** ¿cómo se reconocen? ¿Solo Blue Shield? ¿Cuál es el campo de la fila REV?
8. **Otros payers:** ¿ya se separaron los PDF combinados anteriores a septiembre? ¿Se aprueba que el bot mueva archivos de Unposted a Posted?
9. **Para toda escritura:** ¿quién aprueba cada posteo y con qué usuario de eCW escribe el bot?
10. **Tracker:** ¿se agrega la columna G "posted in eCW", como propuso Kai? Confirmar con Karina.
