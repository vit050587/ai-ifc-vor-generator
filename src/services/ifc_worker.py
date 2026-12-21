"""Initial IFC calculation. Session state and HTTP stay in the parent process."""
from pathlib import Path

from src.core.logger import setup_logger

logger = setup_logger(__name__)


def calculate(ifc_path, mode, events, sources=None):
    import ifcopenshell
    from .ifc_project import extract_address
    from .ifc_raw_dump import dump_ifc_elements_raw, RAW_DUMP_FILENAME, RAW_DUMP_JSON_FILENAME
    from .zero_step import IFC_CONSTANTS_FILENAME, zero_step

    folder = Path(ifc_path).parent
    model = ifcopenshell.open(ifc_path)
    try:
        address = extract_address(model)
    except Exception:
        logger.warning("Не удалось извлечь адрес IFC %s", folder.name, exc_info=True)
    else:
        events.send(('address', address))

    events.send(('progress', (15, f'{mode}: выгрузка всех параметров элементов из IFC в корень сессии...')))
    try:
        if dump_ifc_elements_raw(ifc_path, str(folder), model=model, sources=sources):
            events.send(('files', [(RAW_DUMP_FILENAME, None), (RAW_DUMP_JSON_FILENAME, None)]))
    except Exception:
        if sources:
            raise
        logger.warning("Не удалось выгрузить сырые параметры IFC %s", folder.name, exc_info=True)

    events.send(('progress', (20, 'Извлечение элементов из IFC...')))
    if mode == 'ARCH':
        from .architecture.zero_step import zero_step
    elements = zero_step(ifc_path, output_folder=str(folder), write_full_data=False,
                         processing_type=mode, model=model)
    files = [(IFC_CONSTANTS_FILENAME, None)]
    try:
        if mode == 'ARCH':
            from .architecture.selection_template_builder import build_selection_parameters, OUTPUT_FILENAME
        else:
            from .selection_template_builder import build_selection_parameters, OUTPUT_FILENAME
        path = build_selection_parameters(str(folder))
        if path:
            files.append((Path(path).name, OUTPUT_FILENAME))
    except Exception:
        logger.warning("Не удалось создать шаблон параметров IFC %s", folder.name, exc_info=True)

    if mode == 'KR':
        try:
            from .ifc_reference_builder import build_reference_from_ifc
            build_reference_from_ifc(ifc_path, str(folder), mode, elements=elements)
        except Exception:
            logger.warning("Не удалось сформировать справочник IFC %s", folder.name, exc_info=True)
        files.extend([('ifc_elements_output.json', 'все элементы.json'),
                      ('ifc_raw_elements_grouped.json', 'группы элементов.json')])
    events.send(('files', files))


def run(ifc_path, mode, events, models=None):
    with events:
        try:
            if models:
                from .ifc_bundle import combine, REPORT
                sources = combine(models, ifc_path, events)
                events.send(('files', [(REPORT, None)]))
                calculate(ifc_path, mode, events, sources)
            else:
                calculate(ifc_path, mode, events)
        except Exception as exc:
            logger.exception("Ошибка обработки IFC %s", Path(ifc_path).parent.name)
            events.send(('error', f'{type(exc).__name__}: {exc}'))
        else:
            events.send(('done', None))
