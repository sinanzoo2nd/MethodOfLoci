# Method of Loci 2.5D 퍼펫 제작 가이드

이 문서는 Method of Loci Persona Stage용 2.5D 다중 표정·포즈 퍼펫을 처음부터 끝까지 제작하기 위한 표준 실행 설명서입니다.
사용자뿐 아니라 외부 AI 코딩 에이전트나 이미지 생성 워크플로가 이 문서만 읽고 임의의 캐릭터 스탠딩 원화 한 장에서 완성된 `personas/<persona_id>/puppet/` 번들을 재현할 수 있도록 설계했습니다.

## 아키텍처 원칙과 파일 배치

- 단일 진실 소스 SSOT는 항상 `personas/<persona_id>/` 아래에 둡니다.
- 완성된 2.5D 퍼펫 산출물 경로: `personas/<persona_id>/puppet/`
  - 필수 매니페스트: `personas/<persona_id>/puppet/puppet.json`
  - 파츠 이미지: `body.png`, `head_base.png` 및 선택적 확장 PNG 파츠
- 표정·포즈 생성 원본 보관 경로: `personas/<persona_id>/puppet_sources/`
  - 표정 원본 파일명 규칙: `expr_<mood_id>.(png|jpg|webp)`
  - 포즈 원본 파일명 규칙: `pose_<pose_id>.(png|jpg|webp)`
- Persona Stage 사이드카 `sidecars/loci_stage/`는 읽기 전용 뷰어입니다. 파일 생성이나 설정 저장 로직을 사이드카에 추가하지 말고 코어 `loci/visuals.py`, `loci/puppet.py`, Persona Studio `04 비주얼 · 스테이지`, 또는 CLI `adapters/cli.py persona visual`을 통해 관리합니다.
- 시각 자산 우선순위: `Live2D (.model3.json)` -> `2.5D 퍼펫 (puppet/puppet.json)` -> `감정 스테이지 (stage/<state>.*)` -> `포트레이트 아바타 (avatar.*)` 순서로 자동 선택됩니다.

## 사전 요구사항과 입력 원화 규격

- 코어 실행과 번들 검증 `validate_puppet_bundle`은 Python 3.11+ 표준 라이브러리만으로 동작합니다.
- 파츠 분리·인페인팅·자동 정합·다크 QA 시트 생성에는 `Pillow`와 `numpy`가 필요합니다.

```powershell
py -3 -m pip install pillow numpy
```

- 권장 입력 원화 스펙:
  - 투명 배경 RGBA PNG 한 장
  - 정면 또는 정면에 가까운 1:1 정사각형 캔버스, 권장 해상도 `2048x2048`
  - 머리 꼭대기 장식이나 헤드드레스 위에 최소 150px 이상의 투명 여백 확보
  - 눈동자가 정면을 향하고 앞머리가 눈을 완전히 가리지 않는 중립 표정
  - 팔이 몸통 윤곽을 크게 가리지 않는 자연스러운 기본 포즈

## 제작 파이프라인 개요

제작은 단계별로 확장 가능하며, 1단계만 마쳐도 즉시 Persona Stage에서 움직이는 2.5D 퍼펫이 구동됩니다.

- 1단계 최소 구동형 2파츠: `body.png` + `head_base.png` + `puppet.json`
- 2단계 기본 리깅형 12~16파츠: 눈 흰자·홍채·속눈썹 분리, 앞머리 시차, 트윈테일 스프링 물리, 프로시저럴 입 5종
- 3단계 v2 풀팩 29파츠: AI 이미지 편집으로 생성한 10종 표정 오버레이 `face_*.png` + 3종 추가 상반신 포즈 `body_*.png` + 실시간 `loci_mood` 11종 감정 완전 연동

참고용 완성 구현체는 [loci/puppet.py](../loci/puppet.py)의 `build_angela_puppet` 함수입니다. 다른 캐릭터를 제작할 때는 이 함수의 구조를 그대로 따르되 좌표와 색상 마스크만 새 캐릭터에 맞게 교체합니다.

## 좌표 캘리브레이션

임의 캐릭터의 좌표를 추측으로 넣지 말고 반드시 원화 RGBA에서 실측합니다.

```python
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw

im = Image.open("source.png").convert("RGBA").resize((2048, 2048), Image.Resampling.LANCZOS)
arr = np.asarray(im, dtype=np.uint8)
ys, xs = np.where(arr[:, :, 3] > 20)
print("alpha bbox:", int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))

# 머리 영역 확대 그리드를 저장해 눈, 입, 턱, 리본, 앞머리 좌표를 픽셀 단위로 확인
head_crop = im.crop((600, 100, 1450, 800)).copy()
dr = ImageDraw.Draw(head_crop)
for gx in range(600, 1451, 50):
    dr.line([(gx - 600, 0), (gx - 600, 700)], fill=(255, 0, 0, 90), width=1)
    dr.text((gx - 596, 6), str(gx), fill=(255, 40, 40, 220))
for gy in range(100, 801, 50):
    dr.line([(0, gy - 100), (850, gy - 100)], fill=(0, 180, 255, 90), width=1)
    dr.text((6, gy - 96), str(gy), fill=(0, 200, 255, 220))
head_crop.save("calibration_grid.png")
```

그리드 이미지에서 다음 9개 핵심 좌표를 기록합니다.

- `center_x`: 얼굴 정중앙 X 좌표
- `top_y`: 머리 장식 최상단 Y 좌표
- `bottom_y`: 기본 0.68 포트레이트 화면 하단에 걸칠 허벅지·치마 Y 좌표
- `head_pivot`: 턱 끝 바로 아래 목 중심 `[cx, chin_y]`
- `body_pivot`: 가슴 중앙~명치 높이 `[cx, chest_y]`
- `eyes.left` / `eyes.right`: 양쪽 눈 흰자 중심 `cx, cy`, 반지름 `rx, ry`, 상단 속눈썹 `lash_y`, 감겼을 때 위치 `close_y`
- `mouth_center`: 입 정중앙 `[cx, mouth_y]`
- `twintail_l` / `twintail_r` 피벗: 트윈테일이나 긴 옆머리가 있는 경우 묶음 뿌리 좌표, 없으면 생략 가능
- `skin_color`: 볼 또는 콧등 피부 평균 RGB HEX

## 기본 레이어 분리와 인페인팅

`loci/puppet.py`가 제공하는 공용 저수준 헬퍼를 직접 import해 재사용합니다.

- `smooth_mask(mask, blur_radius)`: 안티앨리어싱된 0..1 float 마스크 생성
- `ellipse_mask(h, w, cx, cy, rx, ry)`: 타원 bool 마스크
- `poly_mask(h, w, pts, blur)`: 다각형 float 마스크
- `inpaint_region_from_ring(arr, fill_mask, ring_px, blur_sigma)`: 주변 링 픽셀로 구멍 부드럽게 채우기
- `remove_small_islands(arr, min_pixels)`: 절단면 잔여 미세 점 제거
- `extract_cropped_part(arr, alpha_mask, pad)`: 타이트 바운딩박스 크롭 + `(x, y, w, h)` 반환
- `draw_mouth_variant(kind, width, height, line_rgba)`: 4배 슈퍼샘플링 입 스프라이트 생성 (`smile`, `smug`, `open`, `annoyed`)
- `build_sclera_and_iris_masks(...)`: 눈 흰자·홍채·속눈썹 자동 분리

파츠 분리 시 반드시 지켜야 할 5가지 구조 규칙:

- 목 언더필 필수: `body.png`를 턱선에서 자를 때 목 피부 샘플을 턱 위로 약 30~40px 연장해 채워 넣습니다. 이 작업이 빠지면 고개가 기울거나 호흡할 때 목과 턱 사이에 빈 틈이 벌어집니다.
- 트윈테일 뿌리 연장: `twintail_l`과 `twintail_r`을 분리할 때 머리끈이나 리본은 `head_base`에 100% 남기고, 트윈테일 뿌리는 리본 뒤쪽 안으로 반지름 35px 정도 머리색을 destination-over 합성해 확장합니다. 그래야 스프링 물리로 크게 흔들려도 절단선이 보이지 않습니다. 트윈테일이 없는 단발이나 스트레이트 캐릭터는 `twintail_l`, `twintail_r` 파츠를 아예 생략해도 렌더러가 정상 동작합니다.
- 앞머리 피부 제거: `bangs.png`는 시차 이동 시 눈썹이 이중으로 겹치지 않도록 이마 피부와 눈썹 픽셀을 제외하고 순수 머리카락 스트랜드만 추출합니다.
- `head_base.png` 눈구멍 인페인팅: 눈 흰자·홍채·속눈썹을 떼어낸 자리는 이마 피부색에서 볼 피부색으로 이어지는 수직 그라데이션으로 부드럽게 메우고, 입 자리는 `inpaint_region_from_ring`으로 지웁니다.
- 기본 눈 파츠가 복잡해 생략하고 싶은 경우: 최소 파츠인 `body` + `head_base` + `face_*`만으로도 동작하지만, 평시 커서 시선 추적과 자연스러운 기본 깜빡임을 얻으려면 `eye_sclera_l/r`, `eye_iris_l/r`, `eye_lash_l/r`, `mouth_neutral`까지 분리하는 것을 권장합니다.

## 다중 표정 생성과 정합 파이프라인

실시간 대화 감정 연동 `loci_mood`와 1:1로 맞물리는 정규 11종 감정 ID 규격입니다. `expressions[0]`은 반드시 `id: "default"`로 둡니다.

| 감정 ID | 표시명 | 추천 포즈 | 추천 FX | can_blink | tilt | 표정 연출 핵심 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `default` | Default | `default` | 없음 | `true` | `0.0` | 기본 시선 추적 얼굴, `face` 키 생략 |
| `smug` | Smug | `arms_crossed` | `sparkle` | `true` | `2.8` | 자신감 있는 반눈, 한쪽 입꼬리 비대칭 미소 |
| `scorn` | Scorn | `arms_crossed` | `gloom` | `true` | `-2.0` | 차가운 경멸 반눈, 내려앉은 눈썹, 살짝 찌푸린 작은 입 |
| `happy_closed` | Happy | `default` | `sparkle` | `false` | `-1.8` | 양 눈을 완전히 감은 행복한 웃는 아치 눈, 부드러운 홍조, 환한 미소 |
| `flustered` | Flustered | `default` | `sweat` | `true` | `2.2` | 당황해 살짝 뜬 눈, 진한 볼 홍조, 놀라 살짝 벌린 입 |
| `annoyed` | Annoyed | `arms_crossed` | `anger` | `true` | `-3.0` | 찌푸린 미간, 날카로운 눈매, 불만스러운 뾰로통한 입 |
| `serious` | Serious | `thinking` | 없음 | `true` | `1.6` | 집중한 진지한 눈빛, 단정히 일자로 다문 입 |
| `dead_eyes` | Dead Eyes | `default` | `gloom`, `sweat` | `true` | `-1.2` | 하이라이트가 사라진 텅 빈 동태눈, 무표정한 일자 입 |
| `teasing` | Teasing | `hands_on_hips` | `sparkle` | `false` | `3.4` | 장난스러운 윙크와 혀를 살짝 내민 짓궂은 미소 |
| `shocked` | Shocked | `default` | `sweat` | `true` | `-1.5` | 크게 뜬 눈과 작아진 동공, 놀라 동그랗게 벌린 입 |
| `gentle` | Gentle | `default` | 없음 | `true` | `1.2` | 걱정하거나 다정하게 바라보는 부드러운 눈매, 따뜻한 미소 |

### 표정 원본 크롭 준비

얼굴 중심 512x512 정사각 영역을 흰 배경 `#FFFFFF` 위에 평탄화해 이미지 편집 모델의 기준 입력으로 저장합니다.

```python
from loci.puppet import flatten_rgba_on_white

ref_flat = flatten_rgba_on_white(arr)
fx0, fy0, fw, fh = 802, 188, 512, 512  # 새 캐릭터 머리 기준 512x512 박스
Image.fromarray(ref_flat[fy0 : fy0 + fh, fx0 : fx0 + fw]).save("ref_face_512.png")
```

### 이미지 생성 모델용 표정 프롬프트 템플릿

Nano Banana 등 이미지 편집 모델에 `ref_face_512.png`를 입력으로 넘기고, 아래 프롬프트에서 `<EXPRESSION_DETAIL>`만 표정별로 바꿔 10장을 생성한 뒤 `personas/<id>/puppet_sources/expr_<mood_id>.png`로 저장합니다.

```text
Edit ONLY the facial expression of the anime character in the input image.
Target expression: <EXPRESSION_DETAIL>
Strict preservation rules:
- Keep the exact same 1:1 framing, camera angle, head position, chin contour, ears, neck, hair bangs, hair color, headdress/accessories, linework style, shading, and pure solid white (#FFFFFF) background pixel-aligned with the input image.
- Do NOT rotate, shift, zoom, or redraw the silhouette, bangs, ribbons, or background.
- Modify ONLY eyebrows, eyes, pupils/eyelids, cheek blush, and mouth to match the target expression cleanly in the exact same anime art style.
```

### 자동 L1 정렬과 표정 파츠 추출

`loci.puppet.build_face_overlay_part`를 호출하면 헤드드레스·외곽선처럼 표정이 바뀌어도 불변인 영역을 앵커 삼아 서브픽셀 수준 L1 정렬을 수행하고, 코·턱 피부톤 밝기 차이를 최대 14 범위 안에서 보정한 뒤 페더링 마스크로 `face_<id>.png`를 추출합니다.

```python
from loci.puppet import build_face_overlay_part, poly_mask

# 불변 외곽 앵커 마스크 (512x512 로컬 좌표: 상단 머리장식, 좌우 외곽, 턱 아래)
fyy, fxx = np.ogrid[:fh, :fw]
face_align_mask = ((fyy < 190) | (fxx < 95) | (fxx > 417) | (fyy > 435)) & (arr[fy0 : fy0 + fh, fx0 : fx0 + fw, 3] > 200)

# 눈썹, 눈, 볼, 코, 입만 감싸는 부드러운 페더링 다각형 (2048 전체 좌표)
face_overlay_mask = poly_mask(2048, 2048, face_expr_poly, blur=5.0) * (head_base[:, :, 3].astype(np.float32) / 255.0)

part_img, part_box, shift = build_face_overlay_part(
    arr,
    "personas/<id>/puppet_sources/expr_smug.png",
    crop_box=(fx0, fy0, fw, fh),
    align_mask=face_align_mask,
    overlay_mask=face_overlay_mask,
    skin_anchor_box=(1038, 545, 1078, 564),  # 코 아래/턱 위 중립 피부 영역
)
```

주의 사항:

- `happy_closed`와 `teasing`처럼 눈이 감겨 있거나 윙크 상태인 표정은 `manifest.expressions`에서 반드시 `"can_blink": false`로 지정해야 감긴 눈 위에 프로시저럴 깜빡임 커튼이 덧그려지지 않습니다.
- `face_overlay_mask`의 상단 경계가 앞머리나 헤드드레스를 침범하지 않도록 눈썹 바로 위까지만 감싸십시오.

## 다중 포즈 생성과 무결점 매팅 파이프라인

정규 4종 포즈 ID 규격:

- `default`: 원본 스탠딩 `body.png`
- `arms_crossed`: 가슴 앞에서 팔짱을 낀 당당·불만 포즈
- `hands_on_hips`: 양손을 허리에 올린 자신만만·놀림 포즈
- `thinking`: 한 손으로 턱을 괴거나 태블릿·노트를 든 집중 분석 포즈

### 상반신 기준 크롭 준비

머리 꼭대기부터 허리 아래까지 포함하는 1024x1024 정사각 영역을 흰 배경 위에 평탄화해 저장합니다.

```python
ux0, uy0, uw, uh = 546, 180, 1024, 1024  # 새 캐릭터 상반신 기준 1024x1024 박스
Image.fromarray(ref_flat[uy0 : uy0 + uh, ux0 : ux0 + uw]).save("ref_upper_1024.png")
```

### 이미지 생성 모델용 포즈 프롬프트 템플릿

`ref_upper_1024.png`를 입력으로 넘기고 `<POSE_DETAIL>`만 교체해 3장을 생성한 뒤 `personas/<id>/puppet_sources/pose_<pose_id>.png`로 저장합니다.

```text
Edit ONLY the arms and hands pose of the anime character in the input image.
Target pose: <POSE_DETAIL>
Strict preservation rules:
- Keep the exact same 1:1 framing, camera angle, head, face, hair, headdress, shoulder width, torso position, waist/skirt silhouette, outfit details, colors, linework, and pure solid white (#FFFFFF) background pixel-aligned with the input image.
- Do NOT move or resize the head or torso.
- Redraw ONLY the arms, sleeves, hands, and any held prop cleanly in the exact same anime art style on a pure solid white (#FFFFFF) background with crisp outer outlines.
```

### 치명적 매팅 함정 회피 규칙

상반신 포즈 PNG에서 흰 배경을 제거할 때 아래 3가지 규칙을 어기면 다크 UI에서 의상에 검은 구멍이 뚫리거나 팔 안쪽에 하얀 찌꺼기가 남습니다.

- `seed_bottom=False` 절대 엄수: 상반신 1024x1024 크롭의 맨 아래 줄은 캐릭터의 흰 앞치마, 흰 셔츠, 치마를 가로질러 잘립니다. 하단 테두리에서 흰색 플러드필 시드를 뿌리면 흰 의상 내부까지 통째로 투명하게 파먹어 다크 배경에서 시커먼 그림자 구멍이 생깁니다. `build_pose_body_part`는 내부적으로 항상 `seed_bottom=False`를 강제합니다.
- 팔-허리 폐곡선 내부 구멍 시딩: `hands_on_hips`처럼 양팔을 허리에 짚으면 팔 안쪽과 몸통 사이에 외부와 단절된 흰색 삼각형 배경 구멍이 생깁니다. 이 구멍은 외곽 플러드필로 지워지지 않으므로, 1024x1024 크롭 로컬 좌표로 해당 삼각형 내부 박스 `hole_boxes=[(x0, y0, x1, y1), ...]`를 넘겨 순백 픽셀만 추가 시딩해야 합니다.
- 허리선 스티칭 높이 `stitch_y`: 생성된 상반신 포즈와 100% 원본 하반신 `body_arr`을 수직 알파 블렌딩으로 이을 때, `stitch_y`는 반드시 새 포즈의 손끝이나 팔꿈치보다 아래에 두어야 손가락이 잘리지 않습니다. 예를 들어 팔짱·생각 포즈는 허리띠 부근, 허리 손 포즈는 손가락 끝보다 10px 이상 아래에 둡니다.

```python
from loci.puppet import build_pose_body_part

# 머리/헤드드레스(포즈 변경 시 불변)를 앵커로 정렬
uyy, uxx = np.ogrid[:uh, :uw]
pose_align_mask = (uyy < 430) & (arr[uy0 : uy0 + uh, ux0 : ux0 + uw, 3] > 200)

pose_img, pose_box, shift = build_pose_body_part(
    arr,
    body_arr,
    mask_body,
    "personas/<id>/puppet_sources/pose_hands_on_hips.png",
    crop_box=(ux0, uy0, uw, uh),
    align_mask=pose_align_mask,
    stitch_y=1036.0,
    stitch_span=26.0,
    hole_boxes=[(315, 675, 385, 760), (640, 675, 710, 760)],
    neck_box=(1022, 586, 1095, 624),
    neck_sample_y=(624, 632),
)
```

## puppet.json 완전 스키마 레퍼런스

`personas/<id>/puppet/puppet.json`의 전체 계약입니다.

```json
{
  "version": 2,
  "format": "loci-puppet-2.5d",
  "canvas": { "w": 2048, "h": 2048 },
  "default_camera": {
    "center_x": 1058,
    "top_y": 195,
    "bottom_y": 1480,
    "frame_width": 840,
    "top_margin_frac": 0.11,
    "zoom": 1.0
  },
  "skin_color": "#f8eae5",
  "head_pivot": [1058, 612],
  "body_pivot": [1058, 1020],
  "eyes": {
    "max_dx": 11.5,
    "max_dy": 7.5,
    "left": { "cx": 981, "cy": 498, "rx": 39, "ry": 30, "lash_y": 468, "close_y": 512 },
    "right": { "cx": 1133, "cy": 498, "rx": 39, "ry": 30, "lash_y": 468, "close_y": 512 }
  },
  "physics": {
    "twintail_stiffness": 58.0,
    "twintail_damping": 5.8,
    "twintail_max_deg": 14.0
  },
  "poses": [
    { "id": "default", "label": "Default", "part": "body" },
    { "id": "arms_crossed", "label": "Arms Crossed", "part": "body_arms_crossed" }
  ],
  "expressions": [
    {
      "id": "default",
      "label": "Default",
      "mouth": "mouth_neutral",
      "lid": 0.0,
      "tilt": 0.0,
      "pose": "default",
      "fx": [],
      "can_blink": true
    },
    {
      "id": "smug",
      "label": "Smug",
      "face": "face_smug",
      "mouth": "mouth_smug",
      "lid": 0.0,
      "tilt": 2.8,
      "pose": "arms_crossed",
      "fx": ["sparkle"],
      "can_blink": true
    }
  ],
  "parts": {
    "body": { "file": "body.png", "x": 769, "y": 583, "w": 605, "h": 1427, "pivot": [1058, 920] },
    "head_base": { "file": "head_base.png", "x": 844, "y": 191, "w": 430, "h": 452, "pivot": [1058, 612] }
  }
}
```

주요 필드 동작 규칙:

- `default_camera`: 상단 고정 top-anchored 프레이밍을 사용합니다. `top_y`가 뷰포트 상단에서 `top_margin_frac`만큼 내려온 위치에 고정되므로 헤드드레스나 머리카락 끝이 상단 HUD에 잘리지 않습니다. 기본 `top_margin_frac`는 `0.11`, `zoom`은 `1.0`을 권장합니다.
- `hit_zones` (선택): 생략하면 `puppet_engine.js`가 `parts.twintail_l`, `parts.twintail_r`, `parts.head_base`, `parts.body`, `eyes`에서 클릭·드래그 영역을 자동 계산합니다. 특이한 체형이면 아래처럼 수동 `[x0, y0, x1, y1]`을 지정할 수 있습니다.
  - 키: `head`, `cheek`, `body`, 선택적 `twintail_l`, `twintail_r`
- `fx_anchors` (선택): 생략하면 `eyes.left`와 `eyes.right` 상대 비율로 `blush`, `gloom`, `sweat`, `anger`, `sparkle` 위치와 크기가 자동 조정됩니다. 수동 보정이 필요할 때만 `fx_anchors`에 좌표를 지정합니다.
- `parts`: 최소 `body`와 `head_base` 2개만 있어도 로드됩니다. 모든 `file`은 `puppet.json` 기준 상대 경로이며 `x, y, w, h`는 캔버스 좌표계 기준 픽셀 값입니다.
- `fx` 허용 값: `gloom`, `sweat`, `anger`, `sparkle` 4종입니다.

## 필수 검수와 자동 검증 프로토콜

제작을 끝낸 뒤 반드시 아래 3단계 검수를 모두 통과해야 완료로 간주합니다.

### 다크 배경 QA 시트 육안 검수

절대 흰 배경 위에서만 확인하지 마십시오. Persona Stage는 다크 테마 `#121212` 위에서 렌더링되므로, 흰 의상의 투명 구멍이나 외곽 흰색 프린지는 어두운 배경 위에서만 드러납니다.

```powershell
py -3 adapters/cli.py persona visual <persona_id> --qa-sheet qa_dark.png
```

또는 모듈 직접 호출:

```powershell
py -3 -m loci.puppet --qa-sheet personas/<persona_id>/puppet qa_dark.png
```

생성된 `qa_dark.png`를 열어 다음 4가지를 확인합니다.

- 모든 포즈의 흰 옷·앞치마·소매 위에 어두운 구멍이나 얼룩이 없는지 확인
- 팔과 몸통 사이 틈새에 지워지지 않은 흰 삼각형 배경이 남아 있지 않은지 확인
- 모든 표정 오버레이 `face_*`의 외곽선과 피부톤이 `head_base`에 이질감 없이 녹아드는지 확인
- 목과 턱 경계, 앞머리 경계에 단차나 이중 눈썹이 없는지 확인

### 무의존성 번들 스키마 자동 검증

```powershell
py -3 adapters/cli.py persona visual <persona_id> --validate-puppet
```

출력 JSON에서 `"ok": true`, `"errors": []`를 확인합니다. `missing_canonical_moods`와 `missing_canonical_poses`로 실시간 대화 감정 11종·포즈 4종 대비 누락 항목도 한눈에 파악할 수 있습니다.

### 실시간 감정 연동과 스테이지 라이브 검증

```powershell
# 해당 페르소나로 핫스왑
py -3 adapters/cli.py persona switch <persona_id>

# 라이브 감정과 포즈 전환 테스트
py -3 adapters/cli.py mood teasing --pose hands_on_hips --ttl 120
py -3 adapters/cli.py mood serious --pose thinking --ttl 120

# 감정 초기화
py -3 adapters/cli.py mood --clear
```

Persona Studio의 `04 비주얼 · 스테이지` 탭에서 현재 2.5D 퍼펫 파츠 수, 표정·포즈 수, 실시간 감정 상태와 초기화 버튼이 정상 표시되는지 확인하고, Antigravity Persona Stage에서 머리 쓰다듬기, 볼 찌르기, 몸통 클릭, 휠 확대, Shift+드래그 카메라 이동을 점검합니다.

## 다른 AI 모델에 넘기는 원샷 제작 프롬프트

다른 코딩 에이전트나 멀티모달 모델에게 새 캐릭터의 2.5D 퍼펫 제작을 위임할 때 아래 프롬프트를 그대로 복사해 `<persona_id>`와 `<source_png_path>`만 채워 전달하십시오.

```text
Method of Loci의 `docs/PUPPET_25D_GUIDE.md`와 `loci/puppet.py`를 읽고,
페르소나 `<persona_id>`의 2.5D 퍼펫 풀팩을 `personas/<persona_id>/puppet/`에 제작해 주세요.

입력 원화: `<source_png_path>`

반드시 지킬 요구사항:
1. 먼저 원화를 2048x2048 RGBA로 정규화하고 캘리브레이션 그리드를 그려 눈, 입, 턱, 앞머리, 헤어, 카메라 좌표를 실측하세요.
2. `loci/puppet.py`의 공용 헬퍼를 재사용해 기본 파츠(`body`, `head_base`, 눈, 입, 앞머리, 선택적 트윈테일)를 추출하고 목 언더필과 눈·입 인페인팅을 적용하세요.
3. 2차 확장으로 `loci/mood.py`의 정규 11종 감정(`smug`, `scorn`, `happy_closed`, `flustered`, `annoyed`, `serious`, `dead_eyes`, `teasing`, `shocked`, `gentle`)과 추가 포즈(`arms_crossed`, `hands_on_hips`, `thinking`) 원본을 `personas/<persona_id>/puppet_sources/`에 준비하고 `build_face_overlay_part`, `build_pose_body_part`로 정합·매팅하세요.
4. 포즈 배경 제거 시 반드시 `seed_bottom=False`를 유지하고, 팔-허리 사이 닫힌 배경 구멍은 `hole_boxes`로 처리하세요.
5. 완료 전 반드시 `py -3 adapters/cli.py persona visual <persona_id> --qa-sheet qa_dark.png --validate-puppet`을 실행해 어두운 배경 QA 시트를 직접 육안 검수하고, `errors: []`와 결함 0건이 확인된 뒤 보고하세요.
```
