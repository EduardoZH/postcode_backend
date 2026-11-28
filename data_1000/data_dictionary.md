# Словарь данных (data/generated)

## Общие правила и соглашения

- Файлы `data/generated/*.csv` — для загрузки в БД. Папки `data/generated/ml/` и `data/generated/truth/` НЕ загружать: это служебные данные ML и эталон для проверки.
- Расход первого месяца = первое показание − `meters.initial_value` (показание на дату установки отдельной строкой не хранится).
- `readings` — накопленные показания счётчиков (`source=synthetic`), расход считается view бэкенда; все периоды закрыты.
- `requests` — выполненные энергомероприятия (`kind=planned`, `status=done`), `recommendation_id` пустой. После ремонта у отделения новая версия `passport_versions` с `valid_from = completed_at`.
- Коды справочных полей — `dictionary_items.code` (сопоставить с `dictionary_items.id`).
- Коэффициенты 1550/пр по дате ввода здания (разд. II, пп. 7–8): с 01.07.2018 ×0,8; с 01.01.2023 ×0,6 — решить, где хранить (`settings` или `building_norms`).
- Генерация: `python -m src.generate`; данные воспроизводимы (`seed` в `configs/config.yaml`).

## `regions.csv` → таблица `regions`

- **Назначение:** Справочник субъектов РФ, участвующих в симуляции, с городом-центром.
- **Ключ:** `region_code`
- **Число строк:** 8

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `region_code` | `int` | Код региона (натуральный ключ) |
| `name` | `str` | Наименование субъекта РФ |
| `center_city` | `str` | Название города-центра региона (из assumptions.region_centers) |

**Пример строки:**
```csv
region_code,name,center_city
14,Республика Саха (Якутия),Якутск
```

## `climate_cities.csv` → таблица `climate_cities`

- **Назначение:** Климатические нормы выбранных городов по СП 131.13330.2025.
- **Ключ:** `city_id`
- **Число строк:** 20

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `city_id` | `str` | Идентификатор города (натуральный ключ) |
| `city_name` | `str` | Название города |
| `region_code` | `int` | Код региона (FK -> regions.region_code) |
| `t_01` | `float` | Среднемесячная температура воздуха, мес. 01, °C |
| `t_02` | `float` | Среднемесячная температура воздуха, мес. 02, °C |
| `t_03` | `float` | Среднемесячная температура воздуха, мес. 03, °C |
| `t_04` | `float` | Среднемесячная температура воздуха, мес. 04, °C |
| `t_05` | `float` | Среднемесячная температура воздуха, мес. 05, °C |
| `t_06` | `float` | Среднемесячная температура воздуха, мес. 06, °C |
| `t_07` | `float` | Среднемесячная температура воздуха, мес. 07, °C |
| `t_08` | `float` | Среднемесячная температура воздуха, мес. 08, °C |
| `t_09` | `float` | Среднемесячная температура воздуха, мес. 09, °C |
| `t_10` | `float` | Среднемесячная температура воздуха, мес. 10, °C |
| `t_11` | `float` | Среднемесячная температура воздуха, мес. 11, °C |
| `t_12` | `float` | Среднемесячная температура воздуха, мес. 12, °C |
| `t_heat_avg` | `float` | Средняя температура отопительного периода (≤ 8 °C), °C |
| `heat_days` | `int` | Продолжительность отопительного периода, сут |
| `lat` | `float` | Географическая широта, ° |
| `lon` | `float` | Географическая долгота, ° |
| `source` | `str` | Источник климатических норм |
| `valid_from` | `date` | Дата актуальности норм (ISO YYYY-MM-DD) |

**Пример строки:**
```csv
city_id,city_name,region_code,t_01,t_02,t_03,t_04,t_05,t_06,t_07,t_08,t_09,t_10,t_11,t_12,t_heat_avg,heat_days,lat,lon,source,valid_from
14_aldan,Алдан,14,-26.4,-23.8,-15.0,-4.3,5.3,13.9,16.6,13.3,5.2,-6.3,-18.5,-25.3,-13.2,261,58.6,125.39,СП 131.13330.2025,2025-09-09
```

## `offices.csv` → таблица `offices`

- **Назначение:** Карточки отделений почтовой связи (ОПС) с координатами и графиком работы.
- **Ключ:** `office_id`
- **Число строк:** 1000

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `office_id` | `str` | Идентификатор ОПС (натуральный ключ) |
| `code` | `str` | Код ОПС (= office_id) |
| `name` | `str` | Наименование вида «ОПС {city_name} №{номер}» |
| `region_code` | `int` | Код региона (FK -> regions.region_code) |
| `city_id` | `str` | Идентификатор города (FK -> climate_cities.city_id) |
| `lat` | `float` | Широта ОПС (координата города ± 0.05°), ° |
| `lon` | `float` | Долгота ОПС (координата города ± 0.05°), ° |
| `status` | `str` | Статус отделения (active) |
| `opens_at` | `int` | Час открытия отделения, ч (8, 9, 10) |
| `hours_per_week` | `int` | Число рабочих часов в неделю, ч/нед |
| `workdays_per_week` | `int` | Число рабочих дней в неделю, дн/нед (5 или 6) |

**Пример строки:**
```csv
office_id,code,name,region_code,city_id,lat,lon,status,opens_at,hours_per_week,workdays_per_week
office_0001,office_0001,ОПС Санкт-Петербург №1,78,78_sankt_peterburg,59.941576,30.378285,active,9,40,5
```

## `passport_versions.csv` → таблица `passport_versions`

- **Назначение:** Версионированные технические паспорта ОПС (исходная версия и версии после ремонтов).
- **Ключ:** `(office_id, valid_from)`
- **Число строк:** 1032

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `office_id` | `str` | Идентификатор ОПС (FK -> offices.office_id) |
| `valid_from` | `date` | Дата начала действия версии паспорта (ISO YYYY-MM-DD) |
| `area_m2` | `float` | Общая отапливаемая площадь, м² |
| `floors` | `int` | Этажность здания, эт. |
| `ceiling_h` | `float` | Высота потолков, м |
| `build_year` | `int` | Год постройки здания |
| `wall_material` | `str` | Материал стен (dictionary_items.code, wall_materials) |
| `windows` | `str` | Тип остекления (dictionary_items.code, windows) |
| `heating_type` | `str` | Тип отопления (dictionary_items.code, heating_types) |
| `has_itp` | `bool` | Наличие индивидуального теплового пункта (ИТП) |
| `has_weather_control` | `bool` | Наличие погодозависимой автоматики |
| `night_mode` | `bool` | Наличие режима ночного снижения температуры |
| `lighting_type` | `str` | Тип освещения (dictionary_items.code, lighting_types) |
| `staff_count` | `int` | Численность персонала, чел. |
| `building_type` | `str` | Назначение здания (dictionary_items.code, building_types) |
| `status` | `str` | Статус версии паспорта (approved) |

**Пример строки:**
```csv
office_id,valid_from,area_m2,floors,ceiling_h,build_year,wall_material,windows,heating_type,has_itp,has_weather_control,night_mode,lighting_type,staff_count,building_type,status
office_0001,2023-01-01,124.3,2,3.43,1981,brick,pvc,central,True,False,False,led,7,service,approved
```

## `meters.csv` → таблица `meters`

- **Назначение:** Счётчики коммунальных ресурсов по отделениям (один прибор на пару ОПС и ресурс).
- **Ключ:** `meter_id`
- **Число строк:** 3000

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `meter_id` | `str` | Идентификатор счётчика «{office_id}-{resource}» (натуральный ключ) |
| `office_id` | `str` | Идентификатор ОПС (FK -> offices.office_id) |
| `resource` | `str` | Ресурс учёта (dictionary_items.code, resources) |
| `unit` | `str` | Единица измерения (Gcal, m3, kWh) |
| `serial` | `str` | Серийный номер (8 цифр) |
| `installed_at` | `date` | Дата установки счётчика (ISO YYYY-MM-DD) |
| `initial_value` | `int` | Начальное показание при установке (Gcal, m3 или kWh) |

**Пример строки:**
```csv
meter_id,office_id,resource,unit,serial,installed_at,initial_value
office_0001-electricity,office_0001,electricity,kWh,75629331,2023-01-01,556
```

## `readings.csv` → таблица `readings`

- **Назначение:** Ежемесячные накопленные показания счётчиков на последний день месяца.
- **Ключ:** `(meter_id, reading_date)`
- **Число строк:** 108000

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `meter_id` | `str` | Идентификатор счётчика (FK -> meters.meter_id) |
| `reading_date` | `date` | Дата снятия показания — последний день месяца (ISO YYYY-MM-DD) |
| `value` | `float` | Накопленное показание (Gcal до 3 зн., m3 до 2 зн., kWh до 0 зн.) |
| `source` | `str` | Источник показаний (synthetic) |
| `status` | `str` | Статус записи показания (active) |

**Пример строки:**
```csv
meter_id,reading_date,value,source,status
office_0001-electricity,2023-01-31,1682.0,synthetic,active
```

## `reading_periods.csv` → таблица `reading_periods`

- **Назначение:** Статус расчётных периодов сбора показаний по отделениям.
- **Ключ:** `(office_id, month)`
- **Число строк:** 36000

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `office_id` | `str` | Идентификатор ОПС (FK -> offices.office_id) |
| `month` | `str` | Отчётный месяц (YYYY-MM) |
| `status` | `str` | Статус периода (closed) |

**Пример строки:**
```csv
office_id,month,status
office_0001,2023-01,closed
```

## `visitor_counts.csv` → таблица `visitor_counts`

- **Назначение:** Помесячная посещаемость отделений почтовой связи.
- **Ключ:** `(office_id, month)`
- **Число строк:** 36000

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `office_id` | `str` | Идентификатор ОПС (FK -> offices.office_id) |
| `month` | `str` | Отчётный месяц (YYYY-MM) |
| `count` | `int` | Число посетителей за месяц, чел. |
| `source` | `str` | Источник данных (synthetic) |

**Пример строки:**
```csv
office_id,month,count,source
office_0001,2023-01,2901,synthetic
```

## `weather.csv` → таблица `weather`

- **Назначение:** Смоделированная среднесуточная температура наружного воздуха по городам.
- **Ключ:** `(city_id, date)`
- **Число строк:** 21920

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `city_id` | `str` | Идентификатор города (FK -> climate_cities.city_id) |
| `date` | `date` | Календарная дата (ISO YYYY-MM-DD) |
| `t_mean` | `float` | Среднесуточная температура наружного воздуха, °C |

**Пример строки:**
```csv
city_id,date,t_mean
23_armavir,2023-01-01,6.2
```

## `tariffs.csv` → таблица `tariffs`

- **Назначение:** Тарифы на энергоресурсы и воду по регионам с историей индексаций.
- **Ключ:** `(region_code, resource, valid_from)`
- **Число строк:** 96

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `region_code` | `int` | Код региона (FK -> regions.region_code) |
| `resource` | `str` | Ресурс учёта (heat, gas, electricity, water) |
| `price` | `float` | Тариф, ₽ за единицу ресурса (без НДС) |
| `unit` | `str` | Единица ресурса (Gcal, m3, kWh) |
| `valid_from` | `date` | Дата начала действия тарифа (ISO YYYY-MM-DD) |
| `reason` | `str` | Основание установления / изменения тарифа |

**Пример строки:**
```csv
region_code,resource,price,unit,valid_from,reason
14,heat,4500.0,Gcal,2023-01-01,базовый уровень 2023 (допущение)
```

## `requests.csv` → таблица `requests`

- **Назначение:** Заявки на выполненные плановые энергоэффективные мероприятия (ремонты).
- **Ключ:** `(office_id, completed_at)`
- **Число строк:** 32

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `office_id` | `str` | Идентификатор ОПС (FK -> offices.office_id) |
| `kind` | `str` | Вид заявки (planned) |
| `category` | `str` | Категория мероприятия (dictionary_items.code, work_types) |
| `status` | `str` | Статус заявки (done) |
| `title` | `str` | Наименование мероприятия на русском языке |
| `planned_date` | `date` | Плановая дата (= completed_at − 30 дней, ISO YYYY-MM-DD) |
| `completed_at` | `date` | Дата фактического завершения (ISO YYYY-MM-DD) |
| `recommendation_id` | `str` | Ссылка на рекомендацию ML (пусто) |

**Пример строки:**
```csv
office_id,kind,category,status,title,planned_date,completed_at,recommendation_id
office_0538,planned,windows,done,Замена окон,2023-12-07,2024-01-06,
```

## `building_norms.csv` → таблица `building_norms`

- **Назначение:** Базовые удельные нормы расхода тепловой энергии по Приказу Минстроя № 1550/пр.
- **Ключ:** `(building_type, floors, valid_from)`
- **Число строк:** 6

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `building_type` | `str` | Тип здания (dictionary_items.code, building_types) |
| `floors` | `int` | Этажность здания, эт. (1, 2, 3) |
| `q_base` | `float` | Базовая удельная тепловая характеристика, Вт/(м³·°C) |
| `source` | `str` | Нормативный источник (Приказ 1550/пр) |
| `valid_from` | `date` | Дата начала действия нормы (ISO YYYY-MM-DD) |

**Пример строки:**
```csv
building_type,floors,q_base,source,valid_from
service,1,0.266,"Приказ Минстроя России от 17.11.2017 № 1550/пр, прил. 2, строка 5",2018-07-01
```

## `dictionary_items.csv` → таблица `dictionary_items`

- **Назначение:** Единый справочник кодов и русских наименований категориальных полей.
- **Ключ:** `(dictionary, code)`
- **Число строк:** 20

| Колонка | Тип | Единицы / описание |
|---|---|---|
| `dictionary` | `str` | Имя справочника (wall_materials, windows, heating_types и др.) |
| `code` | `str` | Системный код значения |
| `name` | `str` | Человекочитаемое название на русском языке |
| `attrs` | `json` | Дополнительные атрибуты JSON (например {"unit": "Gcal"}), иначе пусто |

**Пример строки:**
```csv
dictionary,code,name,attrs
wall_materials,brick,Кирпич,
```
