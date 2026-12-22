"""Measure exposed vertical IFC faces for a closed, single-level basement."""
import logging

import numpy as np
import shapely as geo

log = logging.getLogger(__name__)


def exterior(meshes, footprint):
    silhouettes = []
    for faces in meshes.values():
        triangles = geo.polygons(faces[:, :, :2])
        outline = geo.union_all(triangles[geo.area(triangles) > 1e-8], grid_size=.001)
        if outline.is_empty:
            return {}
        silhouettes.append(outline)
    # Close model joints up to 50 mm. Never bridge door-sized gaps or extrapolate an open outline.
    union = geo.union_all(silhouettes, grid_size=.001)
    envelope = union.buffer(.025, join_style='mitre').buffer(-.025, join_style='mitre')
    contours = [geo.Polygon(p.exterior) for p in geo.get_parts(envelope) if p.interiors]
    if len(contours) != 1 or not .65 * footprint <= contours[0].area <= footprint * 1.01:
        return {}
    boundary = contours[0].exterior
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


def measure(folder, elements):
    from ..stair_formwork import find_ifc
    from .elements import foundation_pit
    walls = [e for e in elements if e.kind == 'wall' and e.part == 'underground']
    if not walls or any(e.external_wall for e in walls) or len({e.storey_elevation for e in walls}) > 1:
        return
    path = find_ifc(folder.parent / 'IFC_исходные_параметры.json')
    if not path:
        return
    import ifcopenshell
    import ifcopenshell.geom
    footprint = sum(e.quantity('area') for e in elements if e.kind == 'foundation_slab' and not foundation_pit(e))
    if not footprint:
        return
    try:
        model = ifcopenshell.open(str(path))
        settings = ifcopenshell.geom.settings()
        settings.set('use-world-coords', True)
        meshes = {}
        for wall in walls:
            shape = ifcopenshell.geom.create_shape(settings,model.by_guid(wall.guid))
            vertices = np.asarray(shape.geometry.verts).reshape(-1,3)
            meshes[wall.guid] = vertices[np.asarray(shape.geometry.faces).reshape(-1,3)]
        exposed = exterior(meshes, footprint)
    except (RuntimeError, ValueError, OSError, geo.errors.GEOSException) as exc:
        log.warning('Не удалось проверить контур подземных стен IFC: %s', exc)
        return
    for wall in walls:
        if wall.guid in exposed:
            area, length = exposed[wall.guid]
            wall.external_wall = True
            wall.quantities.update(external_area=area, external_length=length * 1000)
