import re

from engines.api_pool import execute_with_gemini_fallback

def determine_starting_page(settings):
    try:

        prompt = f"""
        You are a B2B sales strategist.
        Product Name: {settings.product_name}
        Product Pitch: {settings.product_description}
        Target Keyword: {settings.target_keywords}

        Based on this product pitch, should we target highly successful companies ranking on Page 1 of Google,
        or struggling companies buried deep in the search results (e.g., Page 5 or 10)?

        Return ONLY a single integer representing the Google search page number to start on (between 1 and 10).
        """

        response_text = execute_with_gemini_fallback(prompt, response_mime_type="text/plain")
        if not response_text:
            return 1

        # Extract the first integer found in the response text, in case it returns text like "Page 5"
        match = re.search(r'\d+', response_text)
        if match:
            page = int(match.group())
            return max(1, min(10, page))
        return 1
    except Exception as e:
        print(f"Gemini AI Strategy Error: {e}")
        return 1
