# B09 – Expected Reimbursement and Variance Engine · Spec de implementación (v1)

**Fuentes:**
- `B09 Expected Reimbursement and Variance Engine.txt`: transcripción de la reunión con Kai, Vignesh y Tom. Los minutos se citan como [Transcripción mm:ss].
- `B09 Expected Reimbursement and Variance Engine.html`: el diagrama.
- **No hay video del B09.** La carpeta solo tiene el diagrama y la transcripción, así que no hay nada marcado como [Video].
- Lo construido y probado para el B02, el B04 y el B06 (sección 0).

**Marcas de origen:**
- **[Código]** Ya existe en el repo `helixona-agent`.
- **[Probado]** Funcionó contra eCW o el portal real.
- **[Transcripción]** Dicho en la reunión.
- **[HTML]** Sale del diagrama.
- **[Propuesta]** Decisión de diseño, no es un requisito.
- **[Pendiente]** Falta confirmar.

> Sin datos de pacientes. Los claims se identifican solo por número de eCW y de payer.

---

## 0. Punto de partida: lo que ya existe **[Código][Probado]**

| Pieza | Qué hace hoy | Cómo la usa el B09 |
|---|---|---|
| **B06**: pestaña "Payer Status", tabla `helixona-payer-status`, `src/payerstatus/` | Entra al portal de Blue Shield (login compartido, MFA de Gmail automático). Encuentra el claim del payer: Patient number = claim de eCW si tiene 4 o más caracteres; si no, apellido + nombre + DOS. Elige el claim ajustado y no el denegado. Lee el detalle y **todas las líneas**: código, unidades, billed, allowed, deductible, copay, coinsurance, paid y nota de denegación. | **Es la fuente de datos del B09 para Blue Shield.** El B09 no necesita un lector nuevo del portal; reutiliza el del B06 o los datos que el B06 ya guardó. |
| Lector `claimlogs` (tabla `helixona-claim-ledger`) | Lee todos los claims de eCW: estado, payer, DOS, saldo, historial de estados (Payment Posting, Paid in Full, Partial Payment, Patient, ERA PAYER DENIED…) y envíos. | Elige qué claims revisar (payer fuera de red, pago ya registrado) y marca si el pago ya está posteado en eCW. |
| Dashboard con pestañas y menú "All bots" | Pestañas abribles y cerrables, CSV, solo lectura, decisiones guardadas en la tabla del bot. | Pestaña nueva **"Reimbursement"**. |

**Datos reales ya leídos por el B06 (17-12-2026) [Probado]:**

| Claim eCW | Claim del payer | Billed | Allowed | Paid | Líneas | Denegadas |
|---|---|---|---|---|---|---|
| 136 | …577002 (ajustado, 11/26/2026) | $2,882.50 | $655.56 | $60.29 | 14 | 1: línea 14, 96374, "included with payment for another procedure performed on the same day" |
| 2524 | …326901 (ajustado y denegado, 09/29/2026) | $2,222.50 | $0.00 | $0.00 | 9 | 9: 8 por "not a preferred provider" y la línea 4 (J3490) por "requires additional information" |
| 4886 | …010102 (ajustado, 12/01/2026) | $2,122.50 | $0.00 | $0.00 | 10 | 10: "submitted documentation does not support service(s) billed" |

Además, en el 136 la línea 2 es **J3490, billed $900.00, allowed $266.23** **[Probado]**. Por el monto, probablemente es vitamina C (ver la regla 2).

---

## 1. Qué hace (y qué NO hace)
- **Objetivo:** detectar **pagos de menos**, sobre todo en la **vitamina C (J3490)**, que es el código con más reembolso. En un claim de $3.000 se esperan unos $1.500, de los cuales entre $800 y $900 vienen de la vitamina C **[Transcripción 10:40–11:30]**.
- **Fase B09A** (así la nombró Kai): para los payers **fuera de red** produce una lista de claims para pelear ("should fight") y otra de los que no conviene pelear ("no fight"), cada uno con su motivo **[Transcripción 35:36–37:32][HTML]**.
- Durante los primeros meses **una persona revisa también los "no fight"** y puede marcarlos "should fight" **[Transcripción 32:30]**.
- **No hace:** no pelea, no apela, no escribe en eCW ni en el portal, no cancela saldos **[Transcripción 32:30][Propuesta, regla F0]**.

---

## 2. Payers y alcance
- **En red** (contrato y fee schedule cargado): **Anthem / Blue Cross of California** y **Medicare Part B**. Son los únicos **[Transcripción 5:30]**.
- **Fuera de red:** todos los demás. El foco principal son **Blue Shield de California y United Healthcare** **[Transcripción 35:13–35:32]**. En los payers en red, entre el 90 y el 95 % de los claims se pagan, y "no es el problema principal" **[Transcripción 35:13]**.
- **Cigna:** fuera de red, pero manda ofertas por correo. Se aceptan entre el 40 y el 50 %; **por debajo del 40 % se marca** **[Transcripción 19:00–20:30]**. Queda fuera de la fase B09A **[Transcripción 34:00]**.
- **B09A = fuera de red, excepto Medicare, Anthem / Blue Cross y Cigna** **[Transcripción 35:36]**.
- **[Propuesta]** Fase A solo con **Blue Shield**, porque ya tenemos su lector del portal. United Healthcare viene después, con su propio lector (su EOB se llama PRA; ver los documentos del B10a).

---

## 3. Reglas de la fase B09A (por claim)

Se aplican al claim del payer **finalizado** que eligió el B06 (el ajustado, no el denegado).

**Regla 1. ¿El allowed llega al 50 % de lo facturado?**
- `allowed_total ≥ 0,50 × billed_total` → pasa **[Transcripción 36:24]**.
- ⚠️ **Contradicción:** antes Vignesh habló de "paid" ("we got $1.500", "paid less than 50 %") **[Transcripción 13:00, 34:00]**, pero al final dijo explícitamente: *"look at the allowed amount, not the paid amount"* **[Transcripción 36:24]**. **[Propuesta]** Usar **allowed**, como lo dijo al final y como lo resumió Kai ("50 % of the allowed amount", **[Transcripción 37:32]**). Mostrar también el % de paid como dato. **[Pendiente]** Confirmar.
- Si falla → **FLAG_UNDER_50**: "probablemente la vitamina C se pagó de menos" **[Transcripción 13:00]**.

**Regla 2. ¿La vitamina C (J3490) está bien pagada?**
- J3490 es un código "catch-all" para varios medicamentos. Como **el EOB no dice qué medicamento es**, se distingue por el **monto facturado** de la línea **[Transcripción 24:30–26:00]**:
  - $125 → metilcobalamina.
  - $40 → complejo B.
  - Vitamina C → el monto **varía según la cantidad** (en la reunión se mencionó "$900"). La lista exacta la va a mandar Vignesh **[Pendiente]**.
- **[Pendiente]** Qué significa "pagada correctamente": la frase está cortada en la transcripción **[Transcripción 36:43]**.
  - **[Propuesta provisional]** Una línea de vitamina C con allowed 0 o paid 0 → **FLAG_VITC_DENIED**.
  - Si tiene allowed > 0, se muestra el % allowed/billed de esa línea, sin marcar, hasta tener el umbral.
- El 136 tiene J3490 $900 con allowed $266,23, que es un 29,6 %.

**Regla 3. ¿Hay códigos de administración denegados?**
- Códigos: **96365, 96366, 96367, 96375** y un quinto que no se entendió bien. En la transcripción dice "96365, 3667, 8, and 96375", así que **probablemente es 96368** **[Transcripción 23:00, 37:07][Pendiente]**.
- Si alguno tiene allowed 0 → **FLAG_ADMIN_DENIED**, aunque el claim pase el 50 %. Es el patrón de Blue Shield **[Transcripción 20:40–21:30]**.
- ⚠️ El **96374** (inyección IV push), denegado en el 136, **no está en la lista** **[Pendiente]**: ¿cuenta como código de administración?

**Resultado del claim:**
- **NO_FIGHT:** pasa las tres reglas **[Transcripción 37:26]**. También se considera "no vale la pena" una línea denegada cuyo reembolso esperado es de 1 a 2 dólares (por ejemplo, metilcobalamina, que paga unos centavos); esas no generan alerta **[Transcripción 24:00–24:30]**.
- **SHOULD_FIGHT:** falla cualquiera de las tres reglas, con la lista de reglas que fallaron.

**Denegación completa (allowed total = 0) [Propuesta]:**
- Los claims 2524 y 4886 tienen todas sus líneas en 0. Eso **no es un pago de menos, es una denegación**, y ya lo trabaja el B06 (nota y Payer Contact), y más adelante el B07.
- El B09 los marca como **FULL_DENIAL → B06/B07**: los muestra con su motivo, pero **no los cuenta como SHOULD_FIGHT por variación**, para no duplicar el trabajo.

**Cuándo se revisa [Transcripción 28:30–30:00]:**
- Vignesh: primero se postea el pago con el bot de posting (incluso si el allowed es 0) y después corre el bot de reembolso esperado. Pero **hace 2 o 3 meses que no se postea nada de Blue Shield en eCW** **[Transcripción 28:10]**.
- **[Propuesta]** Fase A: revisar los claims que en el portal están **FINALIZED** (dato del B06), sin esperar al posting. Mostrar con el registro (`claimlogs`) si el pago **ya está posteado en eCW** (por ejemplo, estado Paid in Full, Partial Payment, Patient o Payment Posting, o un cambio reciente a esos estados).
- Cuando exista el B10 (posting), el disparador natural será "pago posteado".

---

## 4. Fuera de alcance por ahora
- Payers en red (fee schedule) y Cigna (ofertas por correo).
- El 50 % para casos límite (48 o 49 %): Kai preguntó y no hubo una regla general **[Transcripción 15:30]**.
- Pólizas de Blue Shield que pagan "usual and customary" (por ejemplo, una póliza autofinanciada que puede pagar $2.200 a $2.400 de $3.000). Tom: "no lo hemos empujado; es una decisión de negocio" **[Transcripción 17:00–18:00]**.
- Pelear el claim (apelar, llamar): lo hacen personas.

---

## 5. Arquitectura **[Propuesta]**

| Pieza | Propuesta |
|---|---|
| Reglas | `src/reimbursement/rules.py`. Funciones puras: entra el detalle del claim del payer y sus líneas; sale el resultado y las reglas que fallaron. |
| Configuración | `data/reimbursement.json`: payers en red y excluidos, umbral (0,50), base del umbral ("allowed" o "paid"), lista de J3490 por monto, códigos de administración, mínimo que vale la pena pelear por línea, umbral de Cigna (0,40). |
| Datos | **Primero reutilizar** lo que guardó el B06 en `helixona-payer-status` (detalle y líneas del claim elegido). Si un claim no tiene datos del B06 o están viejos, pedir la consulta con el mismo lector del portal. Resultado en una tabla nueva `helixona-reimbursement` (o un campo en la del B06; lo decide el agente). |
| Pestaña | **"Reimbursement"** en el área Payments del menú "All bots". Tarjetas: should fight / no fight / full denial / sin datos. Por claim: billed, allowed, % allowed, paid, % paid, línea de vitamina C, códigos de administración denegados, reglas que fallaron y el motivo. Botones "Should fight" y "No fight" que **solo guardan la decisión humana** (revisión de los primeros meses). CSV. |
| Corrida | Tarea "B09 · Check these claims" (por número) y una tanda: Blue Shield, claims con detalle FINALIZED del B06 que aún no se revisaron o cuyo claim del payer cambió. Sin servicio ni horario. |
| Solo lectura | Nunca escribe en eCW ni en el portal. Sin datos de pacientes en el log ni en la tabla. |

---

## 6. Excepciones **[Propuesta]**
`NO_PAYER_DATA` (el B06 no tiene el claim), `NOT_FINALIZED` (sigue IN PROCESS), `FULL_DENIAL`, `IN_NETWORK_SKIPPED`, `CIGNA_SKIPPED`, `J3490_UNKNOWN_AMOUNT` (un monto que no está en la lista), `READ_INCOMPLETE` (las líneas no suman el total).

---

## 7. Datos de prueba **[Probado] + [Propuesta]**

| Claim | Regla 1 (allowed ≥ 50 %) | Regla 2 (vitamina C) | Regla 3 (administración) | Resultado esperado |
|---|---|---|---|---|
| 136 | 655,56 / 2.882,50 = **22,7 %** → falla | J3490 $900, allowed $266,23 (29,6 %), no denegada → por ahora sin marcar | 96365 pagado; 96374 denegado pero **fuera de la lista** | **SHOULD_FIGHT: FLAG_UNDER_50.** Si el 96374 se agrega a la lista, también FLAG_ADMIN_DENIED |
| 2524 | allowed 0 | — | — | **FULL_DENIAL → B06/B07** |
| 4886 | allowed 0 | — | — | **FULL_DENIAL → B06/B07** |

También el ejemplo de la reunión, como test unitario: billed $2.742,50 y paid $2.000; todos los códigos de administración pagados; una J3490 de $125 (metilcobalamina) denegada, con unos centavos de reembolso esperado → **NO_FIGHT** **[Transcripción 23:00–24:30][HTML]**. El allowed exacto no se dijo, así que en el test se asume allowed ≥ 50 %.

---

## 8. Preguntas para Kai / Vignesh / Tom
1. **La lista de montos facturados de la J3490**: cuáles son vitamina C (según la cantidad), metilcobalamina ($125), complejo B ($40) y otros.
2. **El quinto código de administración**: ¿96368? ¿El 96374 (IV push) cuenta?
3. **¿El 50 % es sobre lo permitido (allowed) o sobre lo pagado (paid)?** Al final Vignesh dijo allowed.
4. **¿Qué significa "vitamina C pagada correctamente"?** ¿Hay un mínimo por línea o por dosis?
5. **Mínimo que vale la pena pelear** por línea (¿$2?, ¿$5?).
6. Reglas para los payers en red (Anthem/Blue Cross: vitamina C que a veces no se paga) y para United Healthcare (cuándo entra).
7. **¿Dónde van los flags y quién pelea?** ¿Solo la pestaña y el CSV? ¿El equipo de Vignesh?
8. **¿Se revisa antes o después del posting en eCW?** Hoy no se postea Blue Shield en eCW.
9. **El documento con el árbol de decisión** que Vignesh prometió **[Transcripción 33:00]**.
