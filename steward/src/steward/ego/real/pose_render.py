"""Fixed orthographic views of measured arm feedback for the multimodal agent."""
import base64
from io import BytesIO
import math

from PIL import Image, ImageDraw, ImageFont

COLORS = {'left': '#51b3ff', 'right': '#ffad54'}
HEAD = '#63deb0'
PANEL = '#121b27'


def font(size):
    try:
        return ImageFont.truetype('DejaVuSans.ttf', size)
    except OSError:
        return ImageFont.load_default()


def render_pose(pose):
    """Return one annotated JPEG. Dimensions are fixed across observations."""
    sheet = Image.new('RGB', (1200, 960), '#080f19')
    title, normal = font(20), font(15)
    for index, (label, yaw, elevation, focus) in enumerate((
            ('Overview', 34, 24, None), ('Top', 90, 90, None),
            ('Left arm  /  side', 0, 0, 'left'), ('Right arm  /  side', 0, 0, 'right'))):
        panel = Image.new('RGB', (590, 423), PANEL)
        draw = ImageDraw.Draw(panel)
        a, e = math.radians(yaw), math.radians(elevation)
        scale = (.245, .238, .25, .25)[index]

        def axis(p):
            x, y, z = p
            u = x*math.cos(a) - y*math.sin(a)
            v = (x*math.sin(a) + y*math.cos(a))*math.sin(e) + z*math.cos(e)
            return u, v

        # Fit both sides at the same scale, including the direction arrows.
        tips = []
        for arm in pose['arms'].values():
            geom = arm['geometry']
            tips.extend(geom['line'])
            for finger in geom['fingers']:
                tips.extend(finger)
            tips.append([v+100*w for v,w in zip(arm['tcp_mm'], arm['approach_xyz'])])
        if pose['head_mm']:
            tips.append(pose['head_mm'])
        us, vs = zip(*(axis(point) for point in tips))
        top, bottom = 50, 376 if focus else 410
        scale = min(scale, 278/max(1, *map(abs, us)), (bottom-top)/max(1, max(vs)-min(vs)))
        origin = min(bottom + scale*min(vs), max(top + scale*max(vs), 229 if index == 1 else 269))

        def project(p):
            u, v = axis(p)
            return round(295 + scale*u), round(origin - scale*v)

        def path(points, color, width=1):
            draw.line([project(p) for p in points], fill=color, width=width, joint='curve')

        def dot(p, radius, color):
            x, y = project(p)
            draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=color, outline=PANEL, width=2)

        head = pose['head_mm']
        view = pose['head_view']
        if head and view and view.get('corners_mm'):
            corners = view['corners_mm']
            for p in corners:
                path([head, p], '#254f4a')
            path([*corners, corners[0]], '#254f4a')
        for j in range(-800, 801, 200):
            if focus:
                path([(-950, 0, j), (950, 0, j)], '#213143')
                path([(j, 0, -600), (j, 0, 900)], '#213143')
            else:
                path([(-800, j, 0), (800, j, 0)], '#213143')
                path([(j, -800, 0), (j, 800, 0)], '#213143')
        if focus:
            path([(-950, 0, 123), (950, 0, 123)], '#4a6078')
            draw.text((16, project((0, 0, 123))[1]-20), 'shoulder', font=normal, fill='#9caec2')
        paths = {s: arm['geometry'] for s, arm in pose['arms'].items()}
        path([g['line'][0] for g in paths.values()], '#637991', 7)
        if head:
            path([(0, 0, 0), head], '#597583', 4)
            dot(head, 10, HEAD)
            if view:
                path([head, [v + 180*w for v, w in zip(head, view['axis_xyz'])]], HEAD, 3)
        for side, geom in paths.items():
            if focus and focus != side:
                continue
            color = COLORS[side]
            line = geom['line']
            path(line[:-1], PANEL, 13)
            path(line[:-1], color, 7)
            for p in line[:5]:
                dot(p, 7, color)
            finger_a, finger_b = geom['fingers']
            path([finger_a[1], finger_a[0], finger_b[0], finger_b[1]], color, 4)
            tip = line[-1]
            dot(tip, 4, '#ffffff')
            approach = pose['arms'][side]['approach_xyz']
            end = [v + 100*w for v, w in zip(tip, approach)]
            path([tip, end], '#eff5ff', 2)
            u, v = project(end)
            x, y = project(tip)
            if math.hypot(u-x, v-y) > 6:
                angle = math.atan2(v-y, u-x)
                for sign in (-1, 1):
                    t = angle + sign*.55
                    draw.line((u, v, u-8*math.cos(t), v-8*math.sin(t)), fill='#eff5ff', width=2)
        draw.text((16, 12), label, font=title, fill=COLORS.get(focus, '#eff5ff'))
        draw.text((574, 16), ('Forward up' if index == 1 else 'Forward right' if focus else 'Oblique'),
                  font=normal, fill='#a2b6ce', anchor='ra')
        if focus:
            arm = pose['arms'][focus]
            text = f"Reach {arm['forward_mm']:.0f} mm    Above shoulder {arm['above_shoulder_mm']:+.0f} mm    Gap {arm['gripper_mm']:.1f} mm"
            draw.text((16, 390), text, font=normal, fill='#dbe7f5')
        sheet.paste(panel, (7 + 597*(index%2), 66 + 430*(index//2)))
    draw = ImageDraw.Draw(sheet)
    draw.text((20, 21), 'ARM POSTURE   /   estimated geometry', font=title, fill='#e1eeff')
    for x, label, color in ((568, 'L   Left', COLORS['left']), (730, 'R   Right', COLORS['right']),
                            (910, 'Head camera' if pose['head_mm'] else 'Head unknown', HEAD)):
        draw.text((x, 21), label, fill=color, font=title)
    draw.text((20, 930), 'Lift frame   /   200 mm grid   /   white arrows = tool direction   /   geometry only, no scene objects',
              fill='#aec1d8', font=normal)
    output = BytesIO()
    sheet.save(output, format='JPEG', quality=91, subsampling=0)
    return dict(camera='arm_skeleton', kind='estimated_geometry', received_at=pose['received_at'],
                age_s=pose['age_s'], jpeg=base64.b64encode(output.getvalue()).decode('ascii'))
