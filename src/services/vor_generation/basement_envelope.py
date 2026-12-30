"""Measure exposed vertical IFC faces for a closed, single-level basement."""
import logging

import numpy as np
import shapely as geo

log = logging.getLogger(__name__)


def _outline(faces):
    triangles = geo.polygons(faces[:, :, :2])
    return geo.union_all(triangles[geo.area(triangles) > 1e-8], grid_size=.001)


def _envelope(meshes, footprint):
    silhouettes = [_outline(faces) for faces in meshes.values()]
    if any(p.is_empty for p in silhouettes):
        return None
    # Close model joints up to 50 mm. Never bridge door-sized gaps or extrapolate an open outline.
    union = geo.union_all(silhouettes, grid_size=.001)
    envelope = union.buffer(.025, join_style='mitre').buffer(-.025, join_style='mitre')
    contours = [geo.Polygon(p.exterior) for p in geo.get_parts(envelope) if p.interiors]
    # Closed shafts inside the outside wall are not additional building contours.
    if len(contours) > 1:
        outer = max(contours, key=lambda p: p.area)
        if not all(outer.covers(p) for p in contours):
            return None
        contours = [outer]
    if len(contours) != 1 or not .65 * footprint <= contours[0].area <= footprint * 1.01:
        return None
    return contours[0]


def exterior(meshes, footprint):
    contour = _envelope(meshes, footprint)
    if contour is None:
        return {}
    boundary = contour.exterior
    strip = boundary.buffer(.0015)
    geo.prepare(strip)
    # Clip each vertical triangle on its own (distance, height) plane.
    # Shared faces between rooms and the backs of perimeter walls have no exterior overlap.
    result = {}
    for guid, faces in meshes.items():
        normals = np.cross(faces[:,1]-faces[:,0], faces[:,2]-faces[:,0])
        vertical = faces[np.abs(normals[:,2]) < 1e-8]
        edges = geo.linestrings(vertical[:,:,:2])
        area, traces = 0., []
        for face in vertical[geo.intersects(strip, edges)]:
            xy = face[:,:2]
            axis = xy[np.argmax(np.linalg.norm(xy-xy[0], axis=1))] - xy[0]
            span = np.linalg.norm(axis)
            if span < 1e-6:
                continue
            axis /= span
            distances = (xy-xy[0]) @ axis
            start = xy[0] + axis * min(distances)
            end = xy[0] + axis * max(distances)
            trace = geo.LineString([start,end])
            for segment in geo.get_parts(trace.intersection(strip)):
                if segment.length < .004:
                    continue
                polygon = geo.Polygon(np.column_stack((distances,face[:,2])))
                low,high = sorted((np.array(segment.coords)[[0,-1]]-xy[0]) @ axis)
                area += polygon.intersection(geo.box(low,face[:,2].min(),high,face[:,2].max())).area
                traces.append(segment)
        if area:
            result[guid] = (float(area), geo.union_all(traces,grid_size=.001).length)
    length = sum(length for _, length in result.values())
    if not .95 * boundary.length <= length <= 1.01 * boundary.length:
        return {}
    return result


def coating_geometry(meshes, slabs, covers):
    """Gross coverage by independent foundation block, separate from net formwork faces."""
    plates = []
    for guid, faces in slabs.items():
        outline = _outline(faces)
        if not isinstance(outline, geo.Polygon) or outline.is_empty:
            return
        # Recesses inside the slab do not change the height of its outer edge.
        vertices = faces.reshape(-1, 3)
        edge = geo.distance(geo.points(vertices[:, :2]), outline.exterior) < .002
        z = np.unique(vertices[edge, 2].round(4))
        if len(z) != 2:
            return
        plates.append((geo.Polygon(outline.exterior), float(z[0]), float(z[1])))
    if not plates or len({top for _, _, top in plates}) != 1:
        return
    base = plates[0][2]
    if any(abs(t[:, :, 2].min() - base) > .01 for t in meshes.values()):
        return
    # Touching pours do not prove a joint. Do not count their shared edge twice.
    if any(p.intersects(q) for i, (p, _, _) in enumerate(plates) for q, _, _ in plates[:i]):
        return
    envelope = _envelope(meshes, sum(p.area for p, _, _ in plates))
    if envelope is None or envelope.difference(geo.union_all([p.buffer(.026) for p, _, _ in plates])).area > .01:
        return
    # Measure up to the top of the first floor slab. Where it ends, use the wall itself.
    levels = []
    for guid, t in covers.items():
        z = np.unique(t[:, :, 2].round(4))
        if len(z) == 2 and z[0] > base:
            levels.append((float(z[1]-base), guid, _outline(t)))
    surfaces = sorted(levels) + sorted((float(t[:, :, 2].max()-base), guid, _outline(t))
                                       for guid, t in meshes.items())
    heights = {}
    sides = ledges = perimeter = 0.
    ids = list(slabs)
    for plate, bottom, top in plates:
        block = envelope.intersection(plate)
        if not isinstance(block, geo.Polygon) or block.area < .65 * plate.area:
            return
        sides += plate.exterior.length * (top-bottom)
        ledges += plate.area - block.area
        block_heights = {}
        remaining = block.exterior
        perimeter += remaining.length
        for height, guid, surface in surfaces:
            if remaining.is_empty:
                break
            if surface.distance(remaining) > .002:
                continue
            rest = remaining.difference(surface.buffer(.002))
            length = remaining.length - rest.length
            if length > 0:
                block_heights[height] = block_heights.get(height, 0.) + length
                ids.append(guid)
            remaining = rest
        if remaining.length > .05 or not block_heights:
            return
        # Round-off and narrow joints use the lowest measured level.
        block_heights[min(block_heights)] += remaining.length
        for h, length in block_heights.items():
            heights[h] = heights.get(h, 0.) + length
    return dict(heights=heights, sides=sides, ledges=ledges, perimeter=perimeter,
                blocks=len(plates), guids=list(dict.fromkeys(ids)))


def block_surfaces(walls_by_source, slabs):
    """Match each independent slab to walls starting on its own level."""
    result = {}
    footprints = []
    for source, slab in slabs.items():
        outline = _outline(slab)
        if not isinstance(outline, geo.Polygon) or outline.is_empty or any(outline.intersects(p) for p in footprints):
            return {}
        footprints.append(outline)
        top = slab[:, :, 2].max()
        walls = {g: t for g, t in walls_by_source[source].items() if abs(t[:, :, 2].min()-top) < .01}
        if not walls:
            continue
        envelope = _envelope(walls, outline.area)
        if envelope is None or envelope.difference(geo.Polygon(outline.exterior).buffer(.03)).area > .01:
            continue
        result[source] = (outline.area, exterior(walls, outline.area))
    return result


def measure(folder, elements, *, coating=False, blocks=None):
    from ..stair_formwork import find_ifc
    from .elements import foundation_pit
    walls = [e for e in elements if e.kind == 'wall' and e.part == 'underground']
    if not walls or (not blocks and (any(e.external_wall for e in walls) or len({e.storey_elevation for e in walls}) > 1)):
        return
    path = find_ifc(folder.parent / 'IFC_исходные_параметры.json')
    if not path:
        return
    import ifcopenshell
    import ifcopenshell.geom
    plates = [e for e in elements if e.kind == 'foundation_slab' and not foundation_pit(e)]
    footprint = sum(e.quantity('area') for e in plates)
    if not footprint:
        return
    try:
        model = ifcopenshell.open(str(path))
        settings = ifcopenshell.geom.settings()
        settings.set('use-world-coords', True)
        def mesh(wall):
            shape = ifcopenshell.geom.create_shape(settings,model.by_guid(wall.guid))
            vertices = np.asarray(shape.geometry.verts).reshape(-1,3)
            return vertices[np.asarray(shape.geometry.faces).reshape(-1,3)]
        meshes = {wall.guid: mesh(wall) for wall in walls}
        if blocks:
            partitions = {src: {w.guid: meshes[w.guid] for w in walls if w.source_model == src} for src in blocks}
            return block_surfaces(partitions, {src: mesh(p) for src, p in blocks.items()})
        exposed = exterior(meshes, footprint)
    except (RuntimeError, ValueError, OSError, geo.errors.GEOSException) as exc:
        log.warning('Не удалось проверить контур подземных стен IFC: %s', exc)
        return
    for wall in walls:
        if wall.guid in exposed:
            area, length = exposed[wall.guid]
            wall.external_wall = True
            wall.quantities.update(external_area=area, external_length=length * 1000)

    if coating and exposed:
        try:
            tops = [w.top_elevation for w in walls if w.top_elevation is not None]
            covers = [e for e in elements if e.kind == 'slab' and e.top_elevation is not None
                      and tops and min(tops) <= e.top_elevation <= max(tops) + .5]
            return coating_geometry(meshes, {p.guid: mesh(p) for p in plates}, {c.guid: mesh(c) for c in covers})
        except (RuntimeError, ValueError, OSError, geo.errors.GEOSException) as exc:
            log.warning('Не удалось проверить поверхности гидроизоляции IFC: %s', exc)
