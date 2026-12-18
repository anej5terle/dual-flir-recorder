#this is kinda module ... the arduino code is missing ... try to get it
import serial
import time

# Establish a serial connection to the Arduino
class Beamblocker():
    def __init__(self, port = 'COM8'):
        self.arduino = serial.Serial(port=port, baudrate=115200, timeout=1)  # Update port as needed

        # #Block the camera 
        #self.block(1)

        # #Block the laser beam
        #self.block(2)
        #time.sleep(1)
        #self.release(1)


    def move_to(self, angle, ch=2):
        'Move a motor to an angle '
        command = f'SET {ch} {angle}'
        self.arduino.write(f"{command}\n".encode())  # Send the command as a string followed by newline
        data = self.arduino.readline().decode().strip()
        if data:
            print(data)
        time.sleep(.2)


    def block(self, ch=2):
    
        if ch==1:
            angle=92
        else:
            angle =85

        self.move_to(angle, ch=ch)
        
    def release(self, ch=2):
    
        if ch==1:
            angle=60
        else:
            angle=120

        self.move_to(angle, ch=ch)

    def bleach(self, tb = 10):


        #Block the camera (1)
        self.block(1)
        time.sleep(1)

        #Release the beam
        self.release(2)
        
        time.sleep(tb) #bleach for tb seconds

        self.block(2)

    def off(self):
        
        self.block(2)
        time.sleep(.5)
        self.release(1)


