from rectangle_utils import get_obb_points
from utils import file_sha256

from functools import cache
from pathlib import Path
from joblib import Memory
from math import atan2, degrees
from typing import Any

import math
import cv2
import numpy as np
import shapely as sh
import pymupdf
import re

from config import settings

memory = Memory("cache", verbose=0)
analyzer_sha256 = file_sha256(Path(__file__))
standard_scales = [2, 2.5, 4, 5, 10, 15, 20, 25, 40, 50, 75, 100, 200, 400, 500, 800, 1000]

class BlueprintScaleAnalyzer:
    def __init__(self) -> None:
        pass

    def assign_scales(self, pdf_path: Path, drawings, pdf_sha256: str | None = None):
        if not drawings:
            return

        if pdf_sha256 is None:
            pdf_sha256 = file_sha256(pdf_path)

        @cache
        def get_page_data():
            with pymupdf.open(pdf_path) as doc:
                page = doc[0]  # первый лист
                return page.get_cdrawings(), page.get_text("dict")

        for drawing in drawings:
            bbox = drawing["object"]["bbox"]
            drawing["scale"] = BlueprintScaleAnalyzer._get_scale_cached(
                self, bbox, pdf_sha256, analyzer_sha256, get_page_data
            )

    @memory.cache(ignore=["self", "get_page_data"])
    def _get_scale_cached(self, bbox, pdf_sha256: str, analyzer_sha256: str, get_page_data):
        geometry, labels = get_page_data()
        lines = self.get_lines_inside_area(geometry, bbox)
        numbers = self.get_numbers_inside_area(labels, bbox)
        size_lines = self.get_size_lines(lines, numbers)

        sizes_mm = {}
        for size_line in size_lines:
            for segment, label in size_line.get("sizes", {}).items():
                sizes_mm[segment] = label["value"]

        scales = self.calculate_scales(sizes_mm)
        median_scale = float(np.median(scales)) if scales else None
        return None if median_scale is None else (1, self._round_scale(median_scale))

    def get_lines_inside_area(self, geometry: list[dict] | None, bbox: dict[str, float]):
        if geometry is None:
            return
        
        area = sh.Polygon(get_obb_points(bbox))
        lines = []

        for path in geometry:
            for item in path["items"]:
                if item[0] != "l":
                    continue

                _, start, end = item
                if start != end and area.covers(sh.LineString([start, end])):
                    lines.append({"start": start, "end": end})


        return lines

    def _round_scale(self, scale: float | None):
        if scale is None:
            return
        
        return min(standard_scales, key=lambda candidate: abs(candidate - scale))

    def get_numbers_inside_area(
        self, labels: dict | None, bbox: dict[str, float]
    ) -> list[dict]:
        if not labels:
            return []

        area = sh.Polygon(get_obb_points(bbox))
        numbers = []

        for block in labels.get("blocks", []):
            if block["type"] != 0:
                continue

            for text_line in block["lines"]:
                for span in text_line["spans"]:
                    text = span["text"].strip()
                    normalized = text.replace(",", ".").replace("−", "-")
                    if not re.fullmatch(
                        r"[+-]?(?:[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+|[0-9]+)(?:\.[0-9]+)?",
                        normalized,
                    ):
                        continue

                    normalized = re.sub(r"[ \u00a0\u202f]", "", normalized)

                    x0, y0, x1, y1 = span["bbox"]
                    center = ((x0 + x1) / 2, (y0 + y1) / 2)

                    if area.covers(sh.Point(center)):
                        numbers.append({
                            "text": text,
                            "value": float(normalized),
                            "center": center,
                            "bbox": span["bbox"],
                            "dir": text_line["dir"],
                        })

        return numbers

    def get_size_lines(self, lines: list[dict], numbers: list[dict[str, Any]]):
        tree = sh.STRtree([sh.LineString([line["start"], line["end"]]) for line in lines])

        size_lines = []

        for i, line in enumerate(lines):
            hits = self.get_line_intersections(i, tree)
            if len(hits) < 4:
                continue

            for hit in hits:
                hit_angle = hit["angle_deg"]
                
                if hit_angle > 44 and hit_angle < 46:
                    point = hit["points"][0]
                    for hit_2 in hits:
                        point_2 = hit_2["points"][0]
                        hit_2_angle = hit_2["angle_deg"]
                        if hit != hit_2:
                            if math.dist(point, point_2) <= 0.5 and hit_2_angle > 89 and hit_2_angle < 91 and all(math.dist(p, point_2) > 0.1 for p in line.get("notches", [])):
                                line.setdefault("notches", []).append(point_2)
            if len(line.get("notches", [])) > 1:
                self._add_number_for_size_line(line, numbers)
                if line.get("sizes", None): 
                    size_lines.append(line)

            if len(size_lines) > 5:
                break
            

        return size_lines

    def _add_number_for_size_line(self, line, numbers: list[dict[str, Any]]):
        notches = sorted(line["notches"], key=lambda p: math.dist(line["start"], p))
        for p1, p2 in zip(notches, notches[1:]):
            length_pt = math.dist(p1, p2)
            middle = self._get_middle_of_line(p1, p2)
            tolerance = 0.1 * length_pt
            segment_direction = (p2[0] - p1[0], p2[1] - p1[1])
            for number in numbers:
                if not self._is_label_parallel(segment_direction, number["dir"]):
                    continue
                number_p = number["center"]
                projection_p = self._project_point_to_segment(number_p, p1, p2)
                if math.dist(projection_p, middle) >= tolerance:
                    continue
                if math.dist(number_p, projection_p) > 20:
                    continue

                sizes = line.setdefault("sizes", {})
                key = (p1, p2)
                best = sizes.get(key)

                if best is None or math.dist(number_p, middle) < math.dist(best["center"], middle):
                    sizes[key] = number


    @staticmethod
    def _is_label_parallel(
        segment_direction: tuple[float, float],
        text_direction: tuple[float, float],
    ) -> bool:
        """Проверяет параллельность подписи и размерной линии с допуском 5°."""
        dx, dy = segment_direction
        tx, ty = text_direction
        length_product = math.hypot(dx, dy) * math.hypot(tx, ty)
        if length_product == 0:
            return False
        dot = dx * tx + dy * ty
        return abs(dot) >= length_product * math.cos(math.radians(5))


    @staticmethod
    def calculate_scales(
        sizes: dict[tuple[tuple[float, float], tuple[float, float]], float],
    ) -> list[float]:
        """Возвращает знаменатели масштабов 1:N по размерам в мм и точкам PDF."""
        scales = []
        for (p1, p2), size_mm in sizes.items():
            length_pt = math.dist(p1, p2)
            if length_pt == 0:
                continue
            scale = (size_mm / length_pt) * (72 / 25.4)
            if scale > 0 and math.isfinite(scale):
                scales.append(scale)
        return scales


    @staticmethod
    def _project_point_to_segment(
        point: tuple[float, float],
        start: tuple[float, float],
        end: tuple[float, float],
    ) -> tuple[float, float]:
        """Возвращает проекцию точки на прямую, проходящую через start и end."""
        dx = end[0] - start[0]
        dy = end[1] - start[1]
        length_squared = dx * dx + dy * dy
        if length_squared == 0:
            return start

        fraction = ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length_squared
        return start[0] + fraction * dx, start[1] + fraction * dy

    def _get_middle_of_line(self, p1: tuple, p2: tuple):
        (x1, y1) = p1
        (x2, y2) = p2
        midpoint = ((x1 + x2) / 2, (y1 + y2) / 2)
        return midpoint

    def get_line_intersections(self, line_index: int, tree: sh.STRtree):
        line = tree.geometries[line_index]
        (x1, y1), (x2, y2) = line.coords
        dx, dy = x2 - x1, y2 - y1
        hits = []

        for other_index in tree.query(line, predicate="intersects"):
            if other_index == line_index:
                continue

            other = tree.geometries[other_index]
            (ax, ay), (bx, by) = other.coords
            ux, uy = bx - ax, by - ay

            cross = dx * uy - dy * ux
            dot = dx * ux + dy * uy
            hits.append({
                "other_index": int(other_index),
                "points": list(line.intersection(other).coords),
                "angle_deg": degrees(atan2(abs(cross), abs(dot))),
            })

        return hits
