import urllib.request
import json

url = "https://ddb.glidernet.org/download/?j=1&t=1"

# Fetch the data
with urllib.request.urlopen(url) as response:
    data = json.loads(response.read().decode('utf-8'))

# Store it in a local file
with open("data/ddb_snapshot.json", "w") as file:
    json.dump(data, file, indent=4)