import talker

class Elliptec(talker.Talker):
    def __init__(self, ID, IP='127.0.0.1', PORT=5001):
        self.ID = ID
        super().__init__(IP, PORT)

    def move_abs(self, pos):
        msg = 'move {} abs {}'.format(self.ID, pos)
        msg = msg.encode('utf-8')
        self.send(msg)

    def move_rel(self, pos):
        msg = 'move {} rel {}'.format(self.ID, pos)
        msg = msg.encode('utf-8')
        self.send(msg)

    def home(self):
        msg = 'home {}'.format(self.ID)
        msg = msg.encode('utf-8')
        self.send(msg)

    def sethome(self):
        msg = 'sethome {}'.format(self.ID)
        msg = msg.encode('utf-8')
        self.send(msg)