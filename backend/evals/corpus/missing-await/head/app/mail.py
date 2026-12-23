async def send(to):
    ...


async def welcome(user):
    user.active = True
    send(user.email)
    return user
