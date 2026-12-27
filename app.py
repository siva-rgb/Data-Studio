"""Where Vercel finds the studio. On your own computer, use: python -m studio"""

from studio.server import create_app

app = create_app(hosted=True)
