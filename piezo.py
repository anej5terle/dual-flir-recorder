import talker

class Piezo(talker.Talker):
    def __init__(self, IP="127.0.0.1", PORT=5002):
        super().__init__(IP, PORT)

    def move_abs(self, pos):
        msg = 'move abs {}'.format(pos)
        msg = msg.encode('utf-8')
        self.send(msg)

    def move_rel(self, pos):
        msg = 'move rel {}'.format(pos)
        msg = msg.encode('utf-8')
        self.send(msg)