# A device to test against: an SSH server, Python and one plain account. Tests only.
FROM python:3.12-alpine
RUN apk add --no-cache openssh-server \
    && adduser -D device && passwd -u device \
    && install -d -m 700 -o device /home/device/.ssh
# It ends by itself, also when the test that started it was killed.
CMD ["sh", "-c", "ssh-keygen -A && exec timeout 1800 /usr/sbin/sshd -D -e -o PasswordAuthentication=no"]
