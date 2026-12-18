import talker

class Camera(talker.Talker):
    def __init__(self, foldername, IP='127.0.0.1', PORT=5000):
        super().__init__(IP, PORT)
        
        msg = 'SETFOLDER {}'.format(foldername)
        msg = msg.encode('utf-8')
        self.send(msg)

    def snapshot(self, imgname):
        msg = 'SNAPSHOT {}.png'.format(imgname).encode('utf-8')
        self.send(msg)

    def recordstart(self, imgname):
        msg = 'RECORDSTART {}.twv'.format(imgname).encode('utf-8')
        self.send(msg)

    def recordstop(self):
        msg = 'RECORDSTOP'.encode('utf-8')
        self.send(msg)        

        
    def recordstart_avi(self, imgname):
        msg = 'RECORDSTART {}.avi'.format(imgname).encode('utf-8')
        self.send(msg)