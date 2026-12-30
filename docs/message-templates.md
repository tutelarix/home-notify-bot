# Telegram message templates

This reference records the approved wording, layout, and icons for Deye and YASNO messages. Use it to implement the agreed designs and review future templates. Dates, group numbers, and readings in the examples are illustrative. The [usage guide](usage.md) describes the bot's current behavior.

- [Deye notifications](#deye-notifications)
- [YASNO notifications](#yasno-notifications)
- [YASNO command replies](#yasno-command-replies)
- [Status and startup replies](#status-and-startup-replies)
- [Inverter readings](#inverter-readings)
- [Daily energy statistics](#daily-energy-statistics)

## Conventions for future templates

- Keep message text in Ukrainian and use the source name wherever a reader needs it to interpret the facts. Mark YASNO events as planned and Deye states as observed. A schedule and an electrical reading can differ.
- Reuse icons by meaning. Use ⚡ for electricity from the grid or the inverter's view of it, 🏠 for apartment metrics, 🔋 for batteries, ⚠️ for a problem, and ✅ for recovery. Use 💡 and ▪️ for intervals with and without supply. A short event heading may use 🟢 for restoration and 🔴 for an outage. The examples preserve the exact icon choices for each message family.
- Use dates and durations when they help the reader. Put a date next to an interval that falls on the following day. When the interval supplies the start time, keep the heading focused on the event. When only the event time is known, show the time alone.
- Use the time label that fits the evidence. «Зафіксовано» identifies an observation or confirmation. «Перевірено» identifies the check associated with the reply. Put the date only once when displaying daily totals.
- Keep a warning next to the date or value it qualifies. For combined status replies, distinguish a current measured Deye state, the current YASNO interval, and the following scheduled interval.
- Use `кВт` for power and `кВт·год` for energy. Use «витрата» for electricity drawn from the grid or batteries and «використання» for apartment consumption or charging. Preserve decimal commas in Ukrainian numbers.

The numbers retain the review sequence. Deye and YASNO notification numbering each starts at 1.

## Deye notifications

### Grid and apartment events

Grid availability and apartment connection use separate signals. A transition notice puts the grid first and the apartment second, with bold text for each confirmed change. An unconfirmed companion state is shown as unknown. The grid can return before the relay closes, as shown in [inverter example #36](#36-the-grid-is-available-while-the-relay-is-open).

When grid availability changes during continuous observation, show the preceding observed interval above the transition time. Use 💡 for the preceding available period and ▪️ for the preceding unavailable period. Show both dates when the interval crosses midnight.

Disconnection notices list distinct active Deye fault codes observed in either of the two matching polls, even if a code clears before confirmation. This replaces the original rule that used the confirmation poll alone. The codes describe what Deye reported during the transition. See [Local Deye measurements](usage.md#local-deye-measurements).

#### 1. External grid signal lost

> ⚡ **Електромережа недоступна**\
> 🏠 Квартира відключена від електромережі\
> 💡 07:00–13:01 (6 год 1 хв)\
> Зафіксовано: 02.12.2026 о 13:01

#### 2. External grid signal restored

> ⚡ **Електромережа доступна**\
> 🏠 Квартира відключена від електромережі\
> ▪️ 13:01–15:20 (2 год 19 хв)\
> Зафіксовано: 02.12.2026 о 15:20

#### 3. Apartment disconnected while the external grid signal remains visible

> ⚡ Електромережа доступна\
> 🏠 **Квартира відключена від електромережі**\
> Зафіксовано: 02.12.2026 о 13:00

##### Variant with an active fault code

> ⚡ Електромережа доступна\
> 🏠 **Квартира відключена від електромережі**\
> ⚠️ Код Deye: **F47**\
> Зафіксовано: 03.12.2026 о 13:00

##### Variant with a battery time estimate

> ⚡ Електромережа доступна\
> 🏠 **Квартира відключена від електромережі**\
> 🔋 Батареї: заряд 68% · витрата 0,85 кВт\
> 🕒 Вимкнення о **23:30** · ще **6 год 20 хв**\
> Зафіксовано: 07.12.2026 о 17:10

#### 4. Apartment connected after the external grid signal returned

> ⚡ Електромережа доступна\
> 🏠 **Квартира підключена до електромережі**\
> Зафіксовано: 02.12.2026 о 15:25

##### Variant with a battery time estimate

> ⚡ Електромережа доступна\
> 🏠 **Квартира підключена до електромережі**\
> 🔋 Батареї: заряд 62% · використання на заряджання 2,40 кВт\
> 🕒 Повна зарядка о **16:12** · ще **1 год 40 хв**\
> Зафіксовано: 07.12.2026 о 14:32

After midnight, an updated forecast still shows its date if it differs from
the apartment transition date in the notice.

> ⚡ Електромережа доступна\
> 🏠 **Квартира підключена до електромережі**\
> 🔋 Батареї: заряд 70% · використання на заряджання 2,00 кВт\
> 🕒 Повна зарядка **04.12 о 01:48** · ще **1 год 48 хв**\
> Зафіксовано: 03.12.2026 о 23:59

#### 5. Apartment disconnected and the external grid signal disappeared in the same poll

> ⚡ **Електромережа недоступна**\
> 🏠 **Квартира відключена від електромережі**\
> 💡 15:20–23:00 (7 год 40 хв)\
> Зафіксовано: 02.12.2026 о 23:00

##### Variant with multiple active fault codes

> ⚡ **Електромережа недоступна**\
> 🏠 **Квартира відключена від електромережі**\
> ⚠️ Код Deye: **F42, F47**\
> 💡 07:00–13:00 (6 год)\
> Зафіксовано: 03.12.2026 о 13:00

#### 6. External grid signal returned and the apartment connected in the same poll

> ⚡ **Електромережа доступна**\
> 🏠 **Квартира підключена до електромережі**\
> ▪️ 23:00–23:45 (45 хв)\
> Зафіксовано: 02.12.2026 о 23:45

##### Overnight variant

> ⚡ **Електромережа доступна**\
> 🏠 **Квартира підключена до електромережі**\
> ▪️ 02.12.2026 · 23:00 – 03.12.2026 · 02:00 (3 год)\
> Зафіксовано: 03.12.2026 о 02:00

### Deye data availability

In #9 and #10, the time shows when the bot confirmed the state after data returned. The transition itself happened at an unknown time during the gap.

#### 7. Deye measurements became unavailable

> ⚠️ **Дані Deye недоступні**\
> Не вдається отримати вимірювання з інвертора.\
> Зафіксовано: 20.11.2026 о 17:32

#### 8. Deye data recovered and grid and apartment states stayed the same

> ✅ **Дані Deye знову доступні**\
> Зафіксовано: 20.11.2026 о 20:48

#### 9. Deye data recovered with the grid unavailable and the apartment disconnected

> ✅ **Дані Deye знову доступні**\
> ⚡ **Електромережа недоступна**\
> 🏠 **Квартира відключена від електромережі**\
> Час переходу невідомий через перерву в спостереженнях.\
> Зафіксовано: 20.11.2026 о 20:48

#### 10. Deye data recovered with the grid available and the apartment connected

> ✅ **Дані Deye знову доступні**\
> ⚡ **Електромережа доступна**\
> 🏠 **Квартира підключена до електромережі**\
> Час переходу невідомий через перерву в спостереженнях.\
> Зафіксовано: 20.11.2026 о 20:48

### Consumption and battery charging

#### 11. High grid consumption

> ⚠️ **Високе споживання електроенергії**\
> ⚡ Загально з електромережі: 4,80 кВт\
> 🏠 Квартира: 2,10 кВт\
> 🔋 Заряджання батарей: 2,60 кВт

#### 12. Grid consumption returned to normal

> ✅ **Споживання електроенергії нормалізувалося**\
> ⚡ Загально з електромережі: 3,90 кВт\
> 🏠 Квартира: 1,70 кВт\
> 🔋 Заряджання батарей: 2,10 кВт

#### 13. High battery discharge

> ⚠️ **Високе розряджання батарей**\
> ⚡ Загальне споживання: 1,20 кВт\
> 🏠 Квартира: 1,15 кВт\
> 🔋 Заряд батарей: 80%

#### 14. Battery discharge returned to normal

> ✅ **Розряджання батарей нормалізувалося**\
> ⚡ Загальне споживання: 0,65 кВт\
> 🏠 Квартира: 0,62 кВт\
> 🔋 Заряд батарей: 77%

#### 15. Charging completed with both battery levels available

The notice shows the power and battery levels from the reading that confirms
completion. Charge levels below 100% can appear in the notice.

> 🔋 **Батареї зарядились**\
> Батарея 1 — 95,6%\
> Батарея 2 — 96,5%\
> ⚡ Заряджання на момент завершення — 20 Вт

#### 16. Charging completed with one battery level unavailable

> 🔋 **Батареї зарядились**\
> Батарея 1 — 95,6%\
> Батарея 2 — дані недоступні\
> ⚡ Заряджання на момент завершення — 20 Вт

## YASNO notifications

### Schedule reminders

Apply the same heading and interval order to short-notice, stale, and next-date reminders. The previous period in #2 and #4 is derived from the YASNO schedule.

#### 1. Thirty minutes before a planned outage

> 📍 Київ · група 2.1\
> ⏳ **За графіком відключення через 30 хв**\
> ▪️ 15:00–20:30 (5 год 30 хв)

#### 2. At the planned start of an outage

> 📍 Київ · група 2.1\
> 🔴 **Відключення за графіком**\
> ▪️ 15:00–20:30 (5 год 30 хв)\
> 💡 Світло було 3 год 30 хв

#### 3. Thirty minutes before a planned restoration

> 📍 Київ · група 2.1\
> ⏳ **За графіком відновлення через 30 хв**\
> 💡 11:30–15:00 (3 год 30 хв)

#### 4. At the planned restoration time

> 📍 Київ · група 2.1\
> 🟢 **Відновлення за графіком**\
> 💡 11:30–15:00 (3 год 30 хв)\
> ▪️ Світла не було 5 год

#### 5. Restoration reminder when schedule freshness is unconfirmed

> 📍 Київ · група 2.1\
> ⏳ **За графіком відновлення через 30 хв**\
> 💡 11:30–15:00 (3 год 30 хв)\
> Актуальність не підтверджена.

#### 6. Outage reminder for an event on the following date

> 📍 Київ · група 2.1\
> ⏳ **За графіком відключення через 30 хв**\
> ▪️ 18.11.2026 · 00:00–02:00 (2 год)

### Schedule publication, revisions, and group changes

A schedule revision can include an imminent-event reminder. If the group changes, use the previous and current group numbers. The unpublished section in #11 has its own status line.

#### 7. Tomorrow's schedule is first published

> 📍 Київ · група 2.1\
> 🗓 **Завтра, 18.11.2026 (Середа)**\
> За графіком YASNO:\
> 　 💡 00:00–08:00 (8 год)\
> 　 ▪️ 08:00–10:00 (2 год)\
> 　 💡 10:00–00:00 (14 год)

#### 8. A published schedule for tomorrow changes

> 📍 Київ · група 2.1\
> 📝 **Графік змінився**
>
> 🗓 **Завтра, 18.11.2026 (Середа)**\
> За графіком YASNO:\
> 　 💡 00:00–10:00 (10 год)\
> 　 ▪️ 10:00–12:00 (2 год)\
> 　 💡 12:00–00:00 (12 год)

#### 9. Today's schedule changes shortly before an outage

> 📍 Київ · група 2.1\
> 📝 **Графік змінився**
>
> 📌 **Сьогодні, 17.11.2026 (Вівторок)**\
> За графіком YASNO:\
> 　 💡 00:00–13:00 (13 год)\
> 　 ▪️ 13:00–14:00 (1 год)\
> 　 💡 14:00–00:00 (10 год)
>
> ⏳ **Відключення через 15 хв**

#### 10. The group changes and both schedules are published

> 📍 Київ · група 2.1\
> 📍 **Група змінилася: 51.3 → 49.1**
>
> 📌 **Сьогодні, 17.11.2026 (Вівторок)**\
> За графіком YASNO:\
> 　 💡 00:00–13:00 (13 год)\
> 　 ▪️ 13:00–14:00 (1 год)\
> 　 💡 14:00–00:00 (10 год)
>
> 🗓 **Завтра, 18.11.2026 (Середа)**\
> За графіком YASNO:\
> 　 💡 00:00–08:00 (8 год)\
> 　 ▪️ 08:00–10:00 (2 год)\
> 　 💡 10:00–00:00 (14 год)

#### 11. The group changes and tomorrow's schedule is unpublished

> 📍 Київ · група 2.1\
> 📍 **Група змінилася: 51.3 → 49.1**
>
> 📌 **Сьогодні, 17.11.2026 (Вівторок)**\
> За графіком YASNO:\
> 　 💡 00:00–13:00 (13 год)\
> 　 ▪️ 13:00–14:00 (1 год)\
> 　 💡 14:00–00:00 (10 год)
>
> 🗓 **Завтра, 18.11.2026 (Середа)**\
> Графік не опублікований

### Emergency outages and YASNO data availability

A confirmed emergency state can end with a new schedule or with a status stating that planned outages do not apply.

#### 12. Emergency outages start

> 📍 Київ · група 2.1\
> ⚠️ **Екстрені відключення**\
> За даними YASNO, графік не діє.

#### 13. The planned schedule resumes with today's data

> 📍 Київ · група 2.1\
> ✅ **Графік знову діє**
>
> 📌 **Сьогодні, 17.11.2026 (Вівторок)**\
> За графіком YASNO:\
> 　 💡 00:00–13:00 (13 год)\
> 　 ▪️ 13:00–14:00 (1 год)\
> 　 💡 14:00–00:00 (10 год)

#### 14. The planned schedule resumes with data for both days

> 📍 Київ · група 2.1\
> ✅ **Графік знову діє**
>
> 📌 **Сьогодні, 17.11.2026 (Вівторок)**\
> За графіком YASNO:\
> 　 💡 00:00–13:00 (13 год)\
> 　 ▪️ 13:00–14:00 (1 год)\
> 　 💡 14:00–00:00 (10 год)
>
> 🗓 **Завтра, 18.11.2026 (Середа)**\
> За графіком YASNO:\
> 　 💡 00:00–08:00 (8 год)\
> 　 ▪️ 08:00–10:00 (2 год)\
> 　 💡 10:00–00:00 (14 год)

#### 15. Emergency outages end and no planned outages apply

> 📍 Київ · група 2.1\
> ✅ **Без планових відключень**\
> За даними YASNO, графік для цієї групи не застосовується.

#### 16. Full YASNO verification has failed for over twenty minutes

> ⚠️ Понад 20 хв не вдається перевірити дані YASNO.

#### 17. Full YASNO verification has resumed

> ✅ Перевірку даних YASNO відновлено.

## YASNO command replies

Include a published tomorrow schedule as soon as it is available. Show a confirmed unpublished tomorrow status from 19:00 Kyiv time. In #21 the earlier tomorrow intervals appear below the warning for that date. The footer shows the last successful check in the illustrated failure cases.

The `/status` examples in this section show its YASNO portion. When Deye is configured, the inverter portion goes first.

### 18. `/power_schedule` before 19:00 with no published schedule for tomorrow

> 📍 Київ · група 2.1\
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> За графіком YASNO:\
> 　 💡 00:00–04:30 (4 год 30 хв)\
> 　 ▪️ 04:30–07:30 (3 год)\
> 　 💡 07:30–14:30 (7 год)\
> 　 ▪️ 14:30–19:30 (5 год)\
> 　 💡 19:30–00:00 (4 год 30 хв)
>
> 🟢 Відновлення о 19:30
>
> 🔄 Перевірено: 20.11.2026 о 15:50

### 19. `/power_schedule` from 19:00 with no published schedule for tomorrow

> 📍 Київ · група 2.1\
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> За графіком YASNO:\
> 　 💡 00:00–04:30 (4 год 30 хв)\
> 　 ▪️ 04:30–07:30 (3 год)\
> 　 💡 07:30–14:30 (7 год)\
> 　 ▪️ 14:30–19:30 (5 год)\
> 　 💡 19:30–00:00 (4 год 30 хв)
>
> 🟢 Відновлення о 19:30
>
> 🗓 **Завтра, 21.11.2026 (Субота)**\
> Графік ще не опублікований
>
> 🔄 Перевірено: 20.11.2026 о 19:00

### 20. `/power_schedule` with a published schedule for tomorrow

> 📍 Київ · група 2.1\
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> За графіком YASNO:\
> 　 💡 00:00–04:30 (4 год 30 хв)\
> 　 ▪️ 04:30–07:30 (3 год)\
> 　 💡 07:30–14:30 (7 год)\
> 　 ▪️ 14:30–19:30 (5 год)\
> 　 💡 19:30–00:00 (4 год 30 хв)
>
> 🟢 Відновлення о 19:30
>
> 🗓 **Завтра, 21.11.2026 (Субота)**\
> За графіком YASNO:\
> 　 💡 00:00–08:00 (8 год)\
> 　 ▪️ 08:00–10:00 (2 год)\
> 　 💡 10:00–00:00 (14 год)
>
> 🔄 Перевірено: 20.11.2026 о 15:50

### 21. `/power_schedule` with today confirmed and tomorrow's check failed

> 📍 Київ · група 2.1\
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> За графіком YASNO:\
> 　 💡 00:00–04:30 (4 год 30 хв)\
> 　 ▪️ 04:30–07:30 (3 год)\
> 　 💡 07:30–14:30 (7 год)\
> 　 ▪️ 14:30–19:30 (5 год)\
> 　 💡 19:30–00:00 (4 год 30 хв)
>
> 🟢 Відновлення о 19:30
>
> 🗓 **Завтра, 21.11.2026 (Субота)**\
> ⚠️ **Не вдалося перевірити графік YASNO**\
> 　 💡 00:00–08:00 (8 год)\
> 　 ▪️ 08:00–10:00 (2 год)\
> 　 💡 10:00–00:00 (14 год)
>
> 🔄 Остання успішна перевірка: 20.11.2026 о 13:43

### 22. `/power_schedule` with an upcoming outage

> 📍 Київ · група 2.1\
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> За графіком YASNO:\
> 　 💡 00:00–04:30 (4 год 30 хв)\
> 　 ▪️ 04:30–07:30 (3 год)\
> 　 💡 07:30–14:30 (7 год)\
> 　 ▪️ 14:30–19:30 (5 год)\
> 　 💡 19:30–00:00 (4 год 30 хв)
>
> 🔴 Відключення о 14:30
>
> 🔄 Перевірено: 20.11.2026 о 14:00

### 23. `/power_schedule` with confirmed emergency outages

> 📍 Київ · група 2.1\
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> ⚠️ **Екстрені відключення**\
> За даними YASNO, графік не діє.
>
> 🔄 Перевірено: 20.11.2026 о 15:50

### 24. `/status` with confirmed emergency outages

> ⚠️ За даними YASNO, екстрені відключення.

#### Today's emergency outages are confirmed and only tomorrow's check failed

> ⚠️ **Не вдалося перевірити графік на 21.11**\
> ⚠️ За даними YASNO, екстрені відключення.

### 25. `/power_schedule` with emergency outages as the last known state

> 📍 Київ · група 2.1\
> ⚠️ **Перевірка YASNO не вдалася**
>
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> Останній відомий стан — екстрені відключення.\
> Нагадування призупинені до свіжого підтвердження.
>
> 🔄 Остання успішна перевірка: 20.11.2026 о 13:43

### 26. `/status` with emergency outages as the last known state

> ⚠️ **Перевірка YASNO не вдалася**\
> Останній відомий стан — екстрені відключення.\
> Нагадування призупинені до свіжого підтвердження.

### 27. `/power_schedule` with a failed check and an earlier schedule

> 📍 Київ · група 2.1\
> ⚠️ **Перевірка YASNO не вдалася**
>
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> Останній відомий графік:\
> 　 💡 00:00–14:30 (14 год 30 хв)\
> 　 ▪️ 14:30–19:30 (5 год)\
> 　 💡 19:30–00:00 (4 год 30 хв)
>
> 🔄 Остання успішна перевірка: 20.11.2026 о 13:43

### 28. `/status` after a failed YASNO check

> ⚠️ **Перевірка YASNO не вдалася**

## Status and startup replies

A normal combined `/status` starts with Deye grid availability, apartment connection, and battery charge. The schedule portion shows current and next confirmed intervals where available. The two schedule intervals share a compact block. In #31, the last line represents the specific status supported by YASNO.

When a fresh battery time estimate is available, it appears below the charge line in `/status`.

> 🔋 Заряд батарей: 62%\
> 🕒 Повна зарядка о **16:12** · ще **1 год 40 хв**

> 🔋 Заряд батарей: 71%\
> 🕒 Вимкнення **30.12 о 13:47** · ще **18 год 36 хв**

### 29. `/status` with a current planned supply period

> ⚡ Електромережа доступна\
> 🏠 Квартира підключена до електромережі\
> 🔋 Заряд батарей: 80%
>
> 🟢 **Зараз за графіком є світло**\
> 💡 07:30–14:30 (7 год)\
> 🔴 **Далі за графіком — відключення**\
> ▪️ 14:30–19:30 (5 год)

### 30. `/status` during a planned outage

> ⚡ Електромережа недоступна\
> 🏠 Квартира відключена від електромережі\
> 🔋 Заряд батарей: 72%
>
> 🔴 **Зараз за графіком відключення**\
> ▪️ 14:30–19:30 (5 год)\
> 🟢 **Далі за графіком — відновлення**\
> 💡 19:30–00:00 (4 год 30 хв)

### 31а. `/status` when today's events ended and tomorrow is unpublished

> ⚡ Електромережа доступна\
> 🏠 Квартира підключена до електромережі\
> 🔋 Заряд батарей: 80%
>
> 🗓 За даними YASNO, графік на завтра не опублікований

### 31б. `/status` when YASNO confirms no planned outages

> ⚡ Електромережа доступна\
> 🏠 Квартира підключена до електромережі\
> 🔋 Заряд батарей: 80%
>
> ✅ За даними YASNO, планових відключень немає.

### 31в. `/status` when YASNO confirms emergency outages

> ⚡ Електромережа недоступна\
> 🏠 Квартира відключена від електромережі\
> 🔋 Заряд батарей: 72%
>
> ⚠️ За даними YASNO, екстрені відключення.

### 32. `/power_schedule` when planned outages do not apply

> 📍 Київ · група 2.1\
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> За даними YASNO, відключення не застосовуються
>
> 🔄 Перевірено: 20.11.2026 о 15:50

### 33. `/status` while waiting for the first YASNO data

> ⚡ Електромережа доступна\
> 🏠 Квартира підключена до електромережі\
> 🔋 Заряд батарей: 80%
>
> Очікуємо свіжі дані YASNO

### 34. `/power_schedule` while waiting for the first YASNO data

> 📍 Київ · група невідома\
> 📌 **Сьогодні, 20.11.2026 (П’ятниця)**\
> ⏳ Очікуємо свіжі дані YASNO

## Inverter readings

The `/inverter` reply shows power, voltage, and frequency in that order. Its battery row shows the reported charge level and power direction. When an estimate is available, the next line shows the local finish time first and the remaining duration second, both in bold. If the finish falls on a different local date from the measurement, include its day and month. A failed check shows the time of the latest attempt and a short reason when available, such as a connection failure, timeout, or invalid response. Use a generic read-failure message when the error category is unknown. Showing specific reasons requires preserving the failure category with the check time.

### 35. The grid is available, the apartment is connected, and batteries are charging

> **Інвертор Deye**\
> ⚡ Електромережа доступна\
> 🏠 Квартира підключена до електромережі\
> ⚡ Електромережа — витрата 1,85 кВт · 231,2 В · 50,00 Гц\
> 🏠 Квартира — використання 0,43 кВт · 231,2 В · 50,00 Гц\
> 🔋 Батареї: заряд 70% · використання на заряджання 1,37 кВт\
> 🕒 Повна зарядка о **14:17** · ще **2 год 17 хв**\
> 🔄 Перевірено: 03.12.2026 о 12:00

#### After charging completion or at startup with only residual charging

> **Інвертор Deye**\
> ⚡ Електромережа доступна\
> 🏠 Квартира підключена до електромережі\
> ⚡ Електромережа — витрата 0,50 кВт · 231,2 В · 50,00 Гц\
> 🏠 Квартира — використання 0,43 кВт · 231,2 В · 50,00 Гц\
> 🔋 Батареї: заряд 95% · використання на заряджання 0,02 кВт\
> 🔄 Перевірено: 03.12.2026 о 14:15

### 36. The grid is available while the relay is open

> **Інвертор Deye**\
> ⚡ Електромережа доступна\
> 🏠 Квартира відключена від електромережі\
> ⚡ Електромережа — витрата 0,00 кВт · 228,0 В · 51,51 Гц\
> 🏠 Квартира — використання 0,43 кВт · 232,6 В · 50,00 Гц\
> 🔋 Батареї: заряд 74% · витрата 0,47 кВт\
> 🔄 Перевірено: 20.11.2026 о 20:43

### 37. The grid is unavailable and the apartment is disconnected

> **Інвертор Deye**\
> ⚡ Електромережа недоступна\
> 🏠 Квартира відключена від електромережі\
> ⚡ Електромережа — витрата 0,00 кВт · 0,0 В · 0,00 Гц\
> 🏠 Квартира — використання 0,94 кВт · 231,2 В · 50,00 Гц\
> 🔋 Батареї: заряд 72% · витрата 1,00 кВт\
> 🕒 Вимкнення о **16:15** · ще **6 год 15 хв**\
> 🔄 Перевірено: 03.12.2026 о 10:00

### 38. The latest attempt failed to connect

> **Інвертор Deye**\
> ⚠️ Не вдалося підключитися до інвертора\
> 🔄 Перевірено: 20.11.2026 о 20:49

#### The response contained an invalid required measurement

> **Інвертор Deye**\
> ⚠️ Некоректна відповідь інвертора\
> 🔄 Перевірено: 20.11.2026 о 20:49

### 39. The first check has not completed

> **Інвертор Deye**\
> ⏳ Очікуємо перші дані Deye\
> 🔄 Перевірено: —

### Battery details from the /inverter button

**🔋 Батареї** sends a separate reply with the cached readings for both packs.

> **🔋 Батарея 1**\
> Заряд — **100%** · Стан за BMS — **100%**\
> Циклів — **23** · Середня температура — **24,5 °C**\
> Різниця напруги між комірками — **62 мВ**
>
> **🔋 Батарея 2**\
> Заряд — **100%** · Стан за BMS — **100%**\
> Циклів — **21** · Середня температура — **23,5 °C**\
> Різниця напруги між комірками — **128 мВ**
>
> 🕒 Останній вимір — 05.12.2026 о 18:02

If a field or an entire pack is unavailable in a fresh observation, use a dash
for each missing value. Show the time of the latest usable battery data in that
observation. Omit the timestamp when there are no usable battery readings.

> **🔋 Батарея 1**\
> Заряд — **97,5%** · Стан за BMS — **100%**\
> Циклів — **23** · Середня температура — **24,5 °C**\
> Різниця напруги між комірками — —
>
> **🔋 Батарея 2**\
> Заряд — — · Стан за BMS — —\
> Циклів — — · Середня температура — —\
> Різниця напруги між комірками — —
>
> 🕒 Останній вимір — 05.12.2026 о 18:02

Before the first completed check, use **⏳ Очікуємо перші дані Deye**.
For a stale observation, show the warning and the observation time. If the latest
check failed, use the applicable Deye failure message in place of the stale warning.

> ⚠️ Немає свіжих вимірів Deye\
> 🕒 Останній вимір — 05.12.2026 о 18:02

## Daily energy statistics

The `/power_stats` reply has **Сьогодні** and **Вчора** buttons. The date and reading time share the title line when a reading exists. Use the incomplete-total warning when the closing reading is unavailable and an earlier reading is shown.

Example #44 shows the confirmed time with and without supply from the external grid. This timeline uses the inverter's frequency observations by default and a verified physical signal when configured. Add elapsed time across the selected day before formatting the totals in hours and minutes. Include earlier confirmed intervals in the totals even when the timeline shows only the 40 most recent rows. Show gaps between confirmed periods with ❔, for example `❔ 19:22–19:35 (13 хв) · Стан невідомий`. Gaps contribute to neither total.

### 40. Today's energy counters without confirmed grid coverage

> 📊 **Статистика за 20.11.2026**, станом на 20:48:12\
> 🏠 Квартира — використання 11,5 кВт·год\
> ⚡ Електромережа — витрата 10,1 кВт·год\
> 🔋 Використання на заряджання: 4,6 кВт·год\
> 🔋 Батареї — витрата 2,9 кВт·год

### 41. Yesterday's totals with the closing reading

> 📊 **Статистика за 19.11.2026**, станом на 23:59:03\
> 🏠 Квартира — використання 12,2 кВт·год\
> ⚡ Електромережа — витрата 11,1 кВт·год\
> 🔋 Використання на заряджання: 5,1 кВт·год\
> 🔋 Батареї — витрата 3,1 кВт·год

### 42. Yesterday's incomplete totals from an earlier reading

> 📊 **Статистика за 02.12.2026**, станом на 21:15:00\
> ⚠️ **Неповний підсумок**\
> 🏠 Квартира — використання 9,8 кВт·год\
> ⚡ Електромережа — витрата 8,4 кВт·год\
> 🔋 Використання на заряджання: 3,9 кВт·год\
> 🔋 Батареї — витрата 2,4 кВт·год
>
> **Наявність електромережі:**\
> 💡 — 1 год, ▪️ — 0 хв\
> **По годинам:**\
> 💡 20:15–21:15 (1 год)

### 43. The selected date has no readings

> 📊 **Статистика за 02.12.2026**\
> За цей день немає вимірювань

### 44. Today's totals with confirmed grid observation periods

> 📊 **Статистика за 02.12.2026**, станом на 15:40:00\
> 🏠 Квартира — використання 5,8 кВт·год\
> ⚡ Електромережа — витрата 6,1 кВт·год\
> 🔋 Використання на заряджання: 1,5 кВт·год\
> 🔋 Батареї — витрата 1,4 кВт·год
>
> **Наявність електромережі:**\
> 💡 — 6 год 21 хв, ▪️ — 2 год 19 хв\
> **По годинам:**\
> 💡 07:00–13:01 (6 год 1 хв)\
> ▪️ 13:01–15:20 (2 год 19 хв)\
> 💡 15:20–15:40 (20 хв)

## Hikvision recorder alerts

### 45. The opening camera event

> 📹 **Камера Вхід — зафіксована подія**\
> 🟨 17:50:22 · Входження в зону

### 46. An archive photo with both events

> 📹 **Камера Вхід — зафіксована подія**\
> 🟨 17:50:22 · Входження в зону\
> ↔️ 17:50:24 · Перетин лінії\
> 🖼 Кадри: 17:50:21 · 17:50:23 · 17:50:28

### 47. Repeated events of the same type in one second

> 📹 **Камера Вхід — зафіксована подія**\
> 🟨 17:50:22 · Входження в зону ×3\
> ↔️ 17:50:24 · Перетин лінії\
> 🖼 Кадри: 17:50:21 · 17:50:23 · 17:50:28

Use the actual camera name and event times. Show the count for repeated events
of the same type from the same camera in one second. Include the frame times
in chronological order when the collage is attached.

If both viewer actions are available, show the buttons in one row as
**Запис події** and **Наживо**. Keep the same URLs when the bot updates the text,
attaches a collage, or edits the caption.

The live player uses the following approved states.

- Підключаємося до камери…
- Прямий ефір недоступний
- Термін дії посилання минув
- Одночасно можна переглядати до двох камер. Спробуйте відкрити цю камеру ще раз, коли один з ефірів завершиться.

### Camera obstruction

The bot sends this opening alert.

> 📹 **Камера Майстерня — зафіксована подія**\
> ⚠️ 17:50:22 · Огляд камери закрито

The bot updates the original alert once the journal confirms recovery.

> 📹 **Камера Майстерня — зафіксована подія**\
> ⚠️ 17:50:22 · Огляд камери закрито\
> ✅ 17:50:28 · Огляд відновлено (6 с)

If the message has a collage, place the recovery above the frame times in its
caption. Keep any existing viewer buttons when adding the recovery.

## Hikvision live camera list

The `/cameras` reply uses one protected inline URL button per named online
camera. Each bracketed row below represents a button with a fictional name.

> 📹 **Камери наживо**
>
> [▶ Майстерня]\
> [▶ Сад]

The following replies have no buttons.

- All configured channels are offline, or the recorder has no configured channels — `Зараз немає доступних камер`
- The list or status cannot be read, or incomplete data does not establish an available camera — `Не вдалося отримати список камер`
- Protected live viewing is unavailable — `Прямий ефір недоступний`
- Hikvision is disabled — `Hikvision не налаштовано.`

When Hikvision live viewing is configured, `/start` includes the line
`/cameras — камери наживо.`
