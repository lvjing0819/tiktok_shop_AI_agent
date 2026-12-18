"""Fallback for systems without Vision. stdin is UID, tab, contact sheet path."""
import sys
import numpy as np
from PIL import Image
from skimage import data
from skimage.feature import Cascade

if __name__ == '__main__':
    detector=Cascade(data.lbp_frontal_face_cascade_filename())
    for line in sys.stdin:
        uid,path=line.rstrip().split('\t')
        with Image.open(path) as im:
            frame=np.asarray(im.convert('RGB').resize((225,123)))
        found=detector.detect_multi_scale(frame,scale_factor=1.2,step_ratio=1.5,
                                          min_size=(24,24),max_size=(74,74),min_neighbor_number=3)
        print(uid,len(found),'',sep='\t')
