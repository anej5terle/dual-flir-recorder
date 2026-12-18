
#this is kinda module ... the arduino code is missing ... try to get it
#import serial
import time
import beamblocker
import sys
sys.path.insert(1, 'Z:\Lab\Meritve\SHGMicroscope\measurement\Wrapper')
import elliptec
import piezo
import camera
import numpy as np
from itertools import product
import os
import glob
from PIL import Image
import imageio.v2 as imageio
from pathlib import Path
from numpy import newaxis




#fold = r'C:\meritev\Anej\bleaching\2026_09_09_F7_3_5um_RU0_tempscan\F73_5um_cooling'
fold = r"C:\meritev\Anej\bleaching\2026_09_18_F7_2B_2um_RU0_tempscan\F72B_2um_cooling"
path = Path(fold)
if path.exists():
    pass
else:
    path.mkdir(exist_ok = True, parents = True)

blocker = beamblocker.Beamblocker(port = 'COM8')
cam = camera.Camera(fold)


tbleach = 0.5
power =  10
tobserve =15

temperature = '56'
spot=111
name_video = f"BleachTime{tbleach:.2f}sPower{power}mW_spot{spot}_T{temperature}degC"

cam.recordstart(name_video)


###### COMMENT THIS ######
blocker.bleach(tb = tbleach)
#blocker.block(2)
#time.sleep(.05)
###### COMMENT THIS ######


###### UNCOMMENT THIS ######
#Release the beam
#blocker.release(1)#
#blocker.release(2)     
#time.sleep(tbleach) #bleach for tb seconds
#blocker.block(2)
###### UNCOMMENT THIS ######

blocker.release(1)
time.sleep(tobserve)


cam.recordstop()


# blocker.release(2)
# # # tbleach = 0.1


# tobserve = 20
# # timesbleach = [0.1, 0.2, 0.5, 1, 2, 4, 5]
# timesbleach = [1]

# for tbleach in timesbleach:
#     name_video = f'BleachTime{tbleach}sTimeObserve{tobserve}s'



#     # blocker.bleach(300)
#     # blocker.release(1)
#     # blocker.release(2)



#     #Start the recording
#     blocker.release(1)
#     cam.recordstart(name_video)
#     time.sleep(2)


#     # #Start bleaching

#     blocker.bleach(tbleach)

#     #Block the laser again just in case
#     blocker.block(2)
#     # time.sleep(.1)

#     blocker.release(1)

#     #Time scale of the process
#     time.sleep(tobserve)


#     cam.recordstop()


#     # time.sleep(30)