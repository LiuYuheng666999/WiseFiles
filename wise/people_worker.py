"""Isolated OpenCV worker; never accepts paths to photos or calls the network."""
import base64
import json
import sys

import cv2
import numpy as np


def main(detector_model, recognition_model):
    cv2.setNumThreads(1)
    yunet = cv2.FaceDetectorYN.create(detector_model, "", (320, 320), .90, .3, 1000)
    sface = cv2.FaceRecognizerSF.create(recognition_model, "")
    result = []
    for encoded in json.load(sys.stdin):
        picture = cv2.imdecode(np.frombuffer(base64.b64decode(encoded, validate=True), dtype=np.uint8),
                             cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
        if picture is None:
            result.append([])
            continue
        h, w = picture.shape[:2]
        yunet.setInputSize((w, h))
        _, found = yunet.detect(picture)
        faces = []
        if found is not None:
            candidates = sorted(found, key=lambda face: -float(face[14]))
            for face in candidates[:24]:
                x, y, fw, fh = map(float, face[:4])
                if min(fw, fh) < 26:
                    continue
                left, top = min(1., max(0., x/w)), min(1., max(0., y/h))
                right, bottom = min(1., max(0., (x+fw)/w)), min(1., max(0., (y+fh)/h))
                if right <= left or bottom <= top:
                    continue
                crop = sface.alignCrop(picture, face)
                vector = sface.feature(crop).ravel().tolist()
                faces.append({"box": [left, top, right-left, bottom-top], "vector": vector})
        result.append(faces)
    json.dump(result, sys.stdout, allow_nan=False)


if __name__ == "__main__":
    main(*sys.argv[1:])
