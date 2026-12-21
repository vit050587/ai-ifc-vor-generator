"""Текст проектной документации. Номера фрагментов XML заменяют страницы PDF."""
from pathlib import Path
from xml.etree import ElementTree as ET

# Коды ОКЕИ в технико-экономических показателях пояснительной записки.
_UNITS = {'006': 'м', '055': 'м²', '113': 'м³', '166': 'кг', '168': 'т', '796': 'шт.'}
_LABELS = {'Street': 'Улица', 'City': 'Город', 'Building': 'Дом', 'District': 'Район',
           'ConstructionDuration': 'Продолжительность строительства',
           'BuildingHeight': 'Высота здания', 'FloorCount': 'Количество этажей',
           'ConcreteClass': 'Класс бетона', 'Height': 'Высота', 'Thickness': 'Толщина'}
_SKIP = {'ImageData', 'BinaryData', 'FileData', 'FileChecksum', 'Signature',
         'Signers', 'IssueAuthor', 'ProjectDocParticipants', 'SNILS', 'Passport'}


def is_xml(source):
    if isinstance(source, (bytes, bytearray)):
        return source[:256].lstrip(b'\xef\xbb\xbf \t\r\n').startswith((b'<', b'\xff\xfe', b'\xfe\xff'))
    return Path(source).suffix.lower() == '.xml'


def stored_name(name, kind):
    from werkzeug.utils import secure_filename
    path = Path(name)
    return (secure_filename(path.stem) or kind) + path.suffix.lower()


class _Text:
    def __init__(self):
        self.path = []
        self.skip = self.size = 0
        self.parts = []
        self.pages = []
        self.page = ''
        self.title = ''

    def doctype(self, *args):
        raise ValueError('В документах XML запрещён DTD')

    def start(self, tag, attrs):
        self.flush()
        if len(self.path) >= 128:
            raise ValueError('Слишком глубокая вложенность XML')
        name = tag.rsplit('}', 1)[-1]
        if name.lower() in ('tei', 'row', 'tr', 'element', 'item') and len(self.page) > 4800:
            self.pages.append(self.page)
            self.page = ''
        self.path.append(name)
        if self.skip or name in _SKIP:
            self.skip += 1
            return
        for key, value in attrs.items():
            if key.lower() in ('name', 'title', 'value', 'unit', 'text', 'наименование', 'значение'):
                self.data(value + ' ')

    def data(self, text):
        if not self.skip:
            self.size += len(text)
            if self.size > 16 * 1024 * 1024:
                raise ValueError('Слишком много текста в XML (лимит 16 млн символов)')
            self.parts.append(text)

    def end(self, tag):
        self.flush()
        name = self.path.pop()
        if name.lower() in ('row', 'tr', 'tei', 'element', 'item', 'paragraph', 'p', 'строка', 'элемент') and not self.skip:
            if self.page and not self.page.endswith('\n\n'):
                self.page += '\n'
        if self.skip:
            self.skip -= 1

    def flush(self):
        text = ' '.join(''.join(self.parts).split())
        self.parts.clear()
        if not text or not self.path:
            return
        tag = self.path[-1]
        if tag == 'Name' and len(self.path) > 1 and self.path[-2] in ('NonIndustrialObject', 'IndustrialObject', 'LinearObject'):
            if not self.title:
                self.title = 'Объект «' + text + '»'
                return
        if tag == 'Measure':
            text = _UNITS.get(text, text)
        if tag in _LABELS:
            text = _LABELS[tag] + ' ' + text
        elif not tag.isascii():
            text = tag + ' ' + text
        for start in range(0, len(text), 4000):
            line = text[start:start + 4000]
            if len(self.page) + len(line) > 6000:
                self.pages.append(self.page)
                self.page = ''
            self.page += line + '\n'

    def close(self):
        if self.page:
            self.pages.append(self.page)
        if self.title:
            self.pages.insert(0, self.title)
        if not self.pages:
            raise ValueError('В XML нет текста для разбора')
        return self.pages


def xml_pages(source):
    parser = ET.XMLParser(target=_Text())
    try:
        if isinstance(source, (bytes, bytearray)):
            parser.feed(source)
        elif hasattr(source, 'read'):
            for block in iter(lambda: source.read(65536), b''):
                parser.feed(block)
        else:
            with Path(source).open('rb') as stream:
                return xml_pages(stream)
        return parser.close()
    except (ET.ParseError, LookupError) as exc:
        raise ValueError(f'Некорректный XML: {exc}') from exc


def document_texts(path):
    if is_xml(path):
        yield from xml_pages(path)
    else:
        import fitz
        with fitz.open(path) as doc:
            for page in doc:
                yield page.get_text()
