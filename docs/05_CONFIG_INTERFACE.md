# 05 · Конфигурация и управление
## MVP: простая веб-форма на localhost или desktop GUI
Локальная форма, никакой регистрации и облачного доступа. Слева настройки, справа большой настоящий кадр сцены. Верхняя строка: сценарий/добыча/фон. Ниже:
- Длительность (сек, мин, часы) с ограничениями и оценкой размера/времени.
- FPS 30/60, 720p/1080p, 4K только после проверки.
- Профиль движения: calm/active/custom; размер тела (% кадра), частота появления, интервалы и количество.
- Контраст: natural/high; при выборе показывать один и тот же кадр.
- Звук: тихо/выкл; пока выкл. Без случайной музыки.
- Seed: показать, заменить, зафиксировать. Реализовать кнопку «Новый вариант» только с изменением seed.
- Сцены из approved registry. Не показывать недоступные ассеты.
- Кнопки «Кадр», «Превью 20 секунд», «Сгенерировать», «Отменить», «Возобновить». Никакого запуска многочасового encode до подтверждения.

Сохранить конфиг как YAML, отображать предупреждения о конфликтующих параметрах, не показывать технические стеки ошибок. Пользователь видит время рендера/скорость/прогресс/превью, результат и отчёт QA.

## Контракты модулей
- Config.load(path) → validated DataModel (Pydantic или dataclass + validation).
- Registry.resolve(id) → asset + immutable hash.
- Scene.load(scene_id) → background/geometry/occluders.
- Timeline.plan(scene, species, config, seed) → event iterator + manifest.
- Renderer.frame(timeline, frame_index) → RGB888 ndarray; тот же кадр для PNG.
- Encoder.start(config, output_path) → streaming sink, writes contiguous frames; success only on exit_code 0 + ffprobe.
- Thumbnail.render(preview_frame, brand_profile) → PNG/JPG.
- QA.inspect(video, manifest) → machine report + checklist ручной приёмки.

Планируемые команды (ещё не реализованы):
```bash
python -m cat_tv validate --config configs/mouse.yaml
python -m cat_tv frame --config configs/mouse.yaml --at 8 --out preview.png
python -m cat_tv preview --config configs/mouse.yaml --seconds 20
python -m cat_tv render --config configs/mouse.yaml
python -m cat_tv thumbnail --job <id>
python -m cat_tv qa --job <id>
python -m cat_tv resume --job <id>
```

Параметры в [example yaml](configs/mouse_meadow.example.yaml) — стартовая гипотеза и формат, а не рабочее готовое CLI. Валидатор проверяет schema_version, формат, разрешение, fps, значения конечны и неотрицательны, диапазоны min<=max, активные слоты допустимы, все ID и версии найдены, сцена поддерживает вид, длительность >= заданной, максимум кадров/свободное место. Защита путей: никаких произвольных путей из формы, shell interpolation, внешних URL или запуска чужих скриптов.
