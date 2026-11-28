# Контракт ML-сервиса (черновик v0.2)

Статус: черновик для Эдуарда и Миши. Готовые блоки: baselines, energy_indicators, model_series, anomalies. Блоки этапов 4 и 6 (норма, рекомендации, M&V) описаны предварительно, поля могут уточниться.

**Изменения v0.1 → v0.2:**
- anomalies: одна строка теперь = **событие** (серия месяцев), а не месяц. Помесячные факт и прогноз берутся из model_series.
- baselines.params: добавлены sigma_pct и threshold_pct (порог аномалий здания), новых колонок в БД не нужно (JSON).
- model_series: строка месяца ремонта с period_kind = work_month и predicted = null.
- params запроса: добавлены пороги аномалий.

## Общие правила

- ML — stateless-калькулятор, в БД не ходит. Бэкенд собирает пакет, вызывает ML и сохраняет ответ.
- Месяц — строка `"YYYY-MM"`, дата — `"YYYY-MM-DD"`.
- Пропуски — `null` (не NaN).
- ML возвращает только физику: Гкал, кВт·ч, м³. Рубли и класс энергоэффективности считает бэкенд.
- Газ: в запросе м³, в ответе (модель, нормализация) Гкал тепла. Перевод: Гкал = м³ × gcal_per_m3 × boiler_efficiency (оба параметра есть в запросе). Для ₽ бэкенд делит обратно.
- Все пороги приходят параметрами запроса. Если параметр не передан, берётся значение по умолчанию (указано ниже).

## Эндпоинты

| Метод | Путь | Что делает |
|---|---|---|
| GET | /health | `{"status": "ok", "ml_version": "..."}` |
| POST | /analyze | пакетный расчёт по сети (модели зданий, нормализация, норма, аномалии, рекомендации, M&V) |
| POST | /predict-norm | норма для одного отделения по паспорту («что если», новые ОПС), этап 4 |

---

## POST /analyze — запрос

Плоские массивы, по одному на таблицу БД: удобно собирать простыми SELECT.

```json
{
  "params": {
    "base_months": 12,
    "cv_rmse_max": 25.0,
    "min_months": 12,
    "opens_at_default": 8.0,
    "typical_year": 2025,
    "t_indoor": 19.0,
    "gcal_per_m3": 0.0081,
    "boiler_efficiency": 0.9,
    "anomaly_k_sigma": 3,
    "anomaly_min_pct": {"heat": 15, "gas": 15, "electricity": 10, "water": 20},
    "anomaly_spike_pct": 200,
    "anomaly_min_run": 2,
    "anomaly_heat_month_dd_share": 0.1
  },
  "climate_cities": [
    {"city_id": "14_aldan", "lat": 58.6,
     "t_01": -26.4, "t_02": -23.8, "t_03": -15.0, "t_04": -4.3, "t_05": 5.3, "t_06": 13.9,
     "t_07": 16.6, "t_08": 13.3, "t_09": 5.2, "t_10": -6.3, "t_11": -18.5, "t_12": -25.3,
     "t_heat_avg": -13.2, "heat_days": 261}
  ],
  "offices": [
    {"office_id": "office_0001", "city_id": "47_vyborg", "lat": 60.72,
     "opens_at": 9, "hours_per_week": 50, "workdays_per_week": 5}
  ],
  "passport_versions": [
    {"office_id": "office_0001", "valid_from": "2023-01-01",
     "area_m2": 269.8, "floors": 1, "ceiling_h": 3.3, "build_year": 2006,
     "wall_material": "brick", "windows": "wood", "heating_type": "central",
     "has_itp": true, "has_weather_control": false, "night_mode": false,
     "lighting_type": "fluorescent", "staff_count": 4, "building_type": "service"}
  ],
  "consumption": [
    {"office_id": "office_0001", "resource": "heat", "month": "2023-01", "value": 12.34, "unit": "Gcal"}
  ],
  "visitor_counts": [
    {"office_id": "office_0001", "month": "2023-01", "count": 6296}
  ],
  "works": [
    {"request_id": 17, "office_id": "office_0016", "kind": "windows", "completed_at": "2024-05-14"}
  ],
  "weather": [
    {"city_id": "47_vyborg", "date": "2023-01-01", "t_mean": -7.4}
  ]
}
```

Пояснения:
- `params`: значения gcal_per_m3 и boiler_efficiency в примере условные, передавать из справочника.
- `params.anomaly_*` (ДОПУЩЕНИЕ, значения по умолчанию как в примере): k_sigma — порог в σ остатков здания; min_pct — минимальный порог отклонения, %; spike_pct — одиночный скачок от этого % считается ошибкой ввода; min_run — месяцев подряд для устойчивого превышения; heat_month_dd_share — тепло проверяется только в месяцы с DD ≥ этой доли от среднего DD месяцев обучения.
- `passport_versions`: только утверждённые версии (`status = approved`). Действующую на дату ML выбирает сам: максимальный `valid_from` ≤ даты.
- `consumption`: месячный расход из view бэкенда (уже с учётом замены счётчиков и `initial_value` для первого месяца). Ресурсы: `heat` (Гкал), `gas` (м³), `electricity` (кВт·ч), `water` (м³).
- `works`: только выполненные работы, влияющие на паспорт (ремонты). По ним ML делит историю на периоды «до» и «после».
- `weather`: суточная, за весь период расхода.
- Объём здания не передаётся: ML считает V = area_m2 × ceiling_h.
- Посетители нужны только для модели воды.

## POST /analyze — ответ

```json
{
  "meta": {"ml_version": "0.1.0", "computed_at": "2026-11-27T18:00:00+03:00",
           "n_offices": 250, "duration_s": 4.2, "warnings": []},
  "baselines": [],
  "model_series": [],
  "energy_indicators": [],
  "norms": [],
  "anomalies": [],
  "recommendations": [],
  "mv_results": []
}
```

### baselines — модели зданий (готово, этап 2)

Одна строка = отделение × ресурс × период. Обычное отделение: один период `base`. Отремонтированное: `pre` (до ремонта) и `post` (после).

| Поле | Тип | Смысл |
|---|---|---|
| office_id | str | |
| resource | str | heat / gas / electricity / water |
| period_kind | str | base / pre / post |
| model_type | str | `3ph` (тепло, газ) или `multivar` (электричество, вода) |
| unit | str | Gcal / kWh / m3 |
| train_from, train_to | "YYYY-MM" | период обучения |
| n_period_months | int | месяцев в периоде |
| n_used_months | int | после исключения грубых ошибок |
| excluded_months | ["YYYY-MM"] | исключённые месяцы (кандидаты в аномалии) |
| params | object | `3ph`: tb, c_gcal_per_day, b1_gcal_per_dd, tb_at_edge, c_at_zero. `multivar`: a, b, c. Для всех: sigma_pct (разброс остатков, %, через MAD) и threshold_pct (порог аномалий этого здания, %) |
| cv_rmse, nmbe | float, % | на периоде обучения (ASHRAE G14, n − p) |
| cv_rmse_out, nmbe_out | float, % или null | на отложенных месяцах |
| is_reliable | bool | CV(RMSE) < cv_rmse_max и период ≥ min_months |
| status | str | ok / insufficient_data |

### model_series — данные для графика модели в карточке ОПС (готово к реализации)

Одна строка = отделение × ресурс × период × месяц. По ней фронт рисует «факт против модели» по месяцам, а для тепла и график-сигнатуру (расход против градусо-дней, классический график ASHRAE).

| Поле | Тип | Смысл |
|---|---|---|
| office_id, resource, period_kind | | связь с baselines; у месяца ремонта period_kind = `work_month`, predicted = null |
| month | "YYYY-MM" | |
| actual | float | факт (газ — в Гкал) |
| predicted | float | прогноз модели |
| dd | float или null | градусо-дни месяца при Tb модели (только heat/gas) |
| in_training | bool | месяц входит в период обучения |
| excluded | bool | исключён как грубая ошибка |

**ВОПРОС к Эдуарду:** где хранить. Вариант 1 — отдельная таблица `model_series` (~27 тыс. строк на 250 ОПС). Вариант 2 — JSONB-поле `series` в baselines. Тот же помесячный прогноз понадобится аномалиям (этап 5), поэтому мне ближе вариант 1.

### energy_indicators — нормализованные показатели (готово, этап 3)

Одна строка = отделение × ресурс × период.

| Поле | Тип | Смысл |
|---|---|---|
| office_id, resource, period_kind, train_from, train_to, unit | | как в baselines |
| normalized_year | float | годовой расход в типовом году (СП 131) |
| per_m2 | float | на м² в год |
| per_staff | float или null | на сотрудника в год (только вода) |
| q_heat_typ, q_base_typ | float или null | Гкал/год: отопительная и постоянная часть (heat/gas) |
| q_norm | float или null | Вт/(м³·°C) по СП 50 / 1550/пр п. 11 — **для класса** |
| q_loss | float или null | Вт/(м³·°C), удельные теплопотери, от климата не зависят — для сравнения зданий |
| gsop | float или null | ГСОП города |
| is_reliable | bool | из baselines |
| norm_value, deviation_pct, reasons | | заполняются на этапе 4 (см. norms) |

Класс энергоэффективности считает бэкенд: q_norm против норматива 1550/пр по этажности (×0,95 при ГСОП ≥ 8000), отклонение % → класс по таблице 1550/пр.

**ВОПРОС к Эдуарду:** в контракте у energy_indicators есть поле `year`. У нас показатель привязан к периоду модели. Предлагаю `year` = год `train_to` и хранить `period_kind`.

### norms — ML-норма (предварительно, этап 4)

| Поле | Тип | Смысл |
|---|---|---|
| office_id, resource | | |
| norm_value | float | сколько должно тратить такое здание (q_loss для тепла, per_m2 / per_staff для остальных) |
| actual_value | float | факт в тех же единицах |
| deviation_pct | float | (факт − норма) / норма × 100 |
| reasons | [{feature, value, contribution}] | SHAP: почему норма такая (например, windows = wood, +0,05) |
| diagnosis | str | bad_building / bad_operation / ok |

### anomalies — аномалии (готово, этап 5)

Одна строка = **событие**: один месяц или серия подряд идущих месяцев, где факт выше прогноза модели здания сильнее порога. Помесячные факт и прогноз для графика — из model_series.

Ищутся только вне периода обучения модели (плюс месяцы, исключённые робастным фильтром). Тепло и газ проверяются только в отопительные месяцы.

| Поле | Тип | Смысл |
|---|---|---|
| office_id, resource | | |
| kind | str | `spike` (один месяц, скачок ≥ anomaly_spike_pct — вероятная ошибка ввода), `sustained_excess` (≥ min_run месяцев подряд выше порога), `single_excess` (один месяц выше порога, слабый сигнал) |
| start_month, end_month | "YYYY-MM" | |
| n_months | int | |
| months | ["YYYY-MM"] | |
| max_deviation_pct, mean_deviation_pct | float, % | (факт − прогноз) / прогноз × 100 по месяцам события |
| threshold_pct | float, % | порог этого здания: max(k_sigma · σ, min_pct) |
| excess_physical | float или null | Σ(факт − прогноз) за событие; у spike — null (ошибка показания, не перерасход) |
| unit | str | Gcal / kWh / m3 (газ — Гкал, как во всём ответе; ₽ — бэкенд) |
| probable_cause | str | `input_error` / `heating_control` (перетоп, регулировка) / `leak` / `off_hours_load` (нагрузка в нерабочее время) |
| severity | str | high (sustained_excess) / medium (spike) / low (single_excess) |

Ограничение: небольшой устойчивый сдвиг (например, сломанная автоматика, +10%) ниже порога тепла не ловится.

### recommendations — рекомендации (предварительно, этап 6)

| Поле | Тип | Смысл |
|---|---|---|
| office_id, resource | | |
| measure | str | код меры (windows, insulation, weather_control, regulation, led, night_mode) |
| diagnosis | str | из norms |
| effect_physical_year | float | экономия в год |
| unit | str | Gcal / kWh / m3 (₽ — бэкенд по тарифу) |
| reasons | [...] | причины из SHAP |
| comfort_ok | bool | мера не нарушает ГОСТ 30494 |

### mv_results — проверка экономии (предварительно, этап 6, ГОСТ Р 56743, метод C)

| Поле | Тип | Смысл |
|---|---|---|
| request_id, office_id, resource | | |
| period_from, period_to | "YYYY-MM" | отчётный период после ремонта |
| predicted_without_measure | float | прогноз модели «до» на погоду периода «после» |
| actual | float | факт |
| saving | float | прогноз − факт |
| unit | str | (₽ — бэкенд по одинаковому тарифному меню, п. 8.1) |

---

## POST /predict-norm (предварительно, этап 4)

Запрос: `{"passport": {...поля паспорта...}, "city_id": "...", "climate_city": {...как в /analyze...}}`.
Ответ: `{"norms": [{"resource", "norm_value", "unit", "reasons": [...]}]}`.
