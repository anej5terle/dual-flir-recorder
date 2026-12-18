import socket

class Talker:
    def __init__(self, IP, PORT):
        self.IP = IP
        self.PORT = PORT

    def send(self, msg):
        self.s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        print(self.IP)
        print(self.PORT)
        self.s.connect((self.IP, self.PORT))
        print(msg)
        print(self.s.send(msg))
        self.s.close()

        
