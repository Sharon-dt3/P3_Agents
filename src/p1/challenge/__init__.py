"""A person can challenge a posted summary in Teams; the agent checks the channel's messages and answers.

find    which messages might be a challenge, and to which summary
judge   one model call about one message, with everything it claims checked in code
decide  what that means for the summary, and the words of the answer
job     one pass: judge, correct, post, and record it
"""
