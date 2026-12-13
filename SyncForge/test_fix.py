import sys
import os
sys.path.insert(0, os.path.dirname(__file__))

from queue_monitor import _escape_wiql, _url_encode_project

print("Testing _escape_wiql and _url_encode_project...")
print(f"_escape_wiql('Business Functions'): {_escape_wiql('Business Functions')}")
print(f"_url_encode_project('Business Functions'): {_url_encode_project('Business Functions')}")

# Test with a project name that has a single quote
print("_escape_wiql('O\\'Brien'): " + _escape_wiql("O'Brien"))

# Test URL encoding
encoded = _url_encode_project("Business Functions")
print(f"Encoded 'Business Functions': {encoded}")
# The encoded version should have %20 for the space
assert "%20" in encoded, "URL encoding should include %20 for space"

print("\nAll tests passed!")
