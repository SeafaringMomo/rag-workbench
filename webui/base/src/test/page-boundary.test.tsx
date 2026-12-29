import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import PageBoundary from '../components/PageBoundary'

/**
 * A page that throws during render must not take the shell down with it: the
 * boundary renders the failure and lets the user navigate away.
 */
function Broken({ explode }: { explode: boolean }) {
  if (explode) throw new Error('页面炸了')
  return <div>正常内容</div>
}

describe('PageBoundary', () => {
  it('shows the error in place of the page instead of unmounting everything', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})

    render(
      <PageBoundary resetKey="/conversions">
        <Broken explode />
      </PageBoundary>,
    )

    expect(screen.getByText('页面无法渲染')).toBeInTheDocument()
    expect(screen.getByText('页面炸了')).toBeInTheDocument()
  })

  it('clears the error when the route changes', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    const { rerender } = render(
      <PageBoundary resetKey="/conversions">
        <Broken explode />
      </PageBoundary>,
    )
    expect(screen.getByText('页面无法渲染')).toBeInTheDocument()

    rerender(
      <PageBoundary resetKey="/usage">
        <Broken explode={false} />
      </PageBoundary>,
    )

    expect(screen.getByText('正常内容')).toBeInTheDocument()
  })
})
