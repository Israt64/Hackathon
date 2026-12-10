from compiler import compile_text
import json

rules = [
    # TEST 1: Amount-based DECLINE
    "If the amount is 50000 Taka or more, decline it as an account takeover, freeze the account, and don't check any further rules.",

    # TEST 2: Elderly customer + Low amount
    "If the customer is elderly, and the amount is 5000 Taka or less, hold it as a social engineering scam, and keep checking the rest.",

    # TEST 3: Failed login detection
    "If the customer has failed to log in 2 or more times in the 45 minutes before this event, hold it as an account takeover, and keep checking the rest.",

    # TEST 4: OR condition
    "If the transaction amount is 50000 Taka or more OR the customer has failed to log in 5 or more times in the 45 minutes before this event, decline it as an account takeover, freeze the account, and don't check any further rules.",

    # TEST 5: Combined AND + OR condition
    "If the customer is elderly AND the transaction amount is 10000 Taka or more OR the customer has failed to log in 5 or more times in the 45 minutes before this event, hold it as an account takeover, and keep checking the rest."
]

for i, rule in enumerate(rules, 1):
    print(f"\n{'='*50}")
    print(f"TEST {i}")
    print("English Rule:", rule)

    try:
        when, then, stop = compile_text(rule)

        print("\nCompiled Condition:")
        print(json.dumps(when, indent=4))

        print("\nDecision:")
        print(then)

        print("\nStop:", stop)

    except Exception as e:
        print("COMPILATION FAILED:", e)

    print("="*50)