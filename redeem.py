import os
import requests
import re
import sys

def get_spl_nyt_link():
    url = "https://www.spl.org/books-and-media/digital-magazines-and-newspapers/the-new-york-times-digital"
    print("Fetching Seattle Public Library page...")
    response = requests.get(url)
    response.raise_for_status()
    
    # Extract the NYT redeem link
    # Try the ezproxy link first
    match = re.search(r'https://ezproxy\.spl\.org/login/nyt', response.text)
    if not match:
        match = re.search(r'https://[^"\'<>\s]*nytimes\.com/subscription/redeem/all-access[^"\'<>\s]*', response.text)
        if not match:
            match = re.search(r'https://[^"\'<>\s]*nytimes\.com/subscription/redeem/[^"\'<>\s]*', response.text)
            if not match:
                raise Exception("Could not find New York Times redeem link on SPL site.")
    
    link = match.group(0).replace('&amp;', '&')
    return link

def send_pushbullet(link):
    pb_token = os.environ.get("PUSHBULLET_TOKEN")
    if not pb_token:
        print("Error: PUSHBULLET_TOKEN environment variable not set. Please set it in GitHub Secrets.")
        sys.exit(1)
        
    print("Sending Pushbullet notification...")
    url = "https://api.pushbullet.com/v2/pushes"
    headers = {
        "Access-Token": pb_token,
        "Content-Type": "application/json"
    }
    data = {
        "type": "link",
        "title": "NYT 72-Hour Pass",
        "body": "It's time to renew your Seattle Public Library New York Times pass! Click the link below to redeem.",
        "url": link
    }
    
    response = requests.post(url, headers=headers, json=data)
    response.raise_for_status()
    print("Notification sent successfully!")

if __name__ == "__main__":
    try:
        url = get_spl_nyt_link()
        print(f"Found URL: {url}")
        send_pushbullet(url)
    except Exception as e:
        print(f"An error occurred: {e}")
        sys.exit(1)
